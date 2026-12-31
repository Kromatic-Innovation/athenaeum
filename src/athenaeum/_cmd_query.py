# SPDX-License-Identifier: Apache-2.0
"""``athenaeum {recall,entity,query-topics,stopwords,test-mcp}`` — read-only query tools.

Five subcommands grouped here because each is a shell-accessible, read-only
query or diagnostic over the compiled wiki / search stack, used by validation
harnesses, hooks, and operator debugging — none mutates the knowledge base.

**One exception (issue athenaeum#2488): ``entity rename``.** A nested sub-action
of ``entity`` (dispatched internally from :func:`cmd_entity` via
``entity_target`, mirroring how ``athenaeum decisions``/``athenaeum dedupe``
dispatch their own verbs) — dry-run by default, ``--apply`` writes
``name:``/``aliases:``, optionally the file slug + inbound wikilinks, takes
the run lock, and is the one mutating path in this otherwise read-only
module. Placed here rather than its own ``_cmd_*.py`` because it is a verb
of the existing ``entity`` noun, not a new top-level command — the actual
rename mechanics live in :mod:`athenaeum.entity_rename` (L4), imported
lazily by :func:`cmd_entity_rename` exactly like every other subcommand
handler in this module imports its library layer.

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
import functools
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from athenaeum import storage
from athenaeum._cli_shared import (
    EXIT_INTERNAL_ERROR,
    EXIT_NOT_FOUND,
    _acquire_or_exit,
    _add_lock_args,
    _iso_date,
    rebuild_recall_index,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT, resolve_cache_dir
from athenaeum.storage import BackendKeyError, dir_view, facade_for, local

if TYPE_CHECKING:
    # Annotation-only (issue athenaeum#886): every `pii` import in this module stays
    # local to its function, per the module docstring's factoring rule, so this
    # never lands on `cli.py`'s top-level import path.
    from athenaeum.pii import ExcludedRecordIndex
    from athenaeum.storage import StorageFacade


def add_query_subparsers(subparsers: argparse._SubParsersAction) -> None:
    """Register ``recall``, ``resolve-handles``, ``entity``, ``query-topics``,
    ``stopwords``, ``test-mcp``."""
    # Local, not module-level: keeps this module's import cost off `cli.py`'s
    # top-level path (see the module docstring's factoring rule). Needed here
    # because `--usage-class` pins its `choices` to the canonical tuple rather
    # than transcribing the class names, which would drift.
    from athenaeum.pii import USAGE_CLASSES

    # test-mcp command — smoke-test the MCP memory setup without a session
    test_mcp_parser = subparsers.add_parser(
        "test-mcp",
        help="Smoke-test MCP remember/recall against a synthetic knowledge dir",
    )
    test_mcp_parser.add_argument(
        "--keep",
        action="store_true",
        help="Don't delete the temp knowledge dir on exit (for debugging)",
    )
    test_mcp_parser.set_defaults(func=cmd_test_mcp)

    # entity command (issue athenaeum#886) — the generic form of the former
    # `person` command (removed in athenaeum#888), reading ANY entity class's
    # excluded record.
    entity_parser = subparsers.add_parser(
        "entity",
        help="One-call read of a SINGLE entity's page by uid, for any entity "
        "class, with an explicit --include-sensitive flag (default off). The "
        "generic form of `person`; prints the same JSON object shape.",
        description="One-call read of a SINGLE entity's page by uid, for any entity class, with an "
        "explicit --include-sensitive flag (default off). The generic form of "
        "`person`; prints the same JSON object shape.\n\nExit codes: 0 on success. 1 "
        "(EXIT_NOT_FOUND) when uid does not resolve to any page. 70 "
        "(EXIT_INTERNAL_ERROR) when uid DOES resolve but the read or JSON "
        "serialization fails (e.g. an unserializable frontmatter value) — distinct "
        "from 1 so a caller cannot mistake 'this entity exists but the read broke' for "
        "'this entity does not exist'.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    entity_parser.add_argument(
        "--uid",
        required=False,
        default=None,
        help="The entity's durable uid. Required for the default read mode (enforced in "
        "cmd_entity, not by argparse: a nested `rename` sub-action below needs its OWN, "
        "independently required `--uid`, and argparse's PARSER-nargs subparsers action "
        "swallows every token after the sub-action name, including any `--uid` meant for THIS "
        "parser — so this one can no longer be `required=True` at the argparse level without "
        "breaking `entity rename --uid ...`).",
    )
    entity_parser.add_argument(
        "--class",
        dest="entity_class",
        default="person",
        help="The page's `type:` (person, vendor, …). Selects which excluded "
        "SURFACE is read — a `person` page's record lives on the `pii` "
        "surface — while the page itself is resolved by uid whatever its "
        "type. Default: person.",
    )
    entity_parser.add_argument(
        "--include-sensitive",
        dest="include_sensitive",
        action="store_true",
        help="Include the actual sensitive values (default: off — withheld "
        "fields carry a redaction marker instead). The same flag, under the "
        "same name, as `recall --include-sensitive`.",
    )
    entity_parser.add_argument(
        "--usage-class",
        action="append",
        choices=list(USAGE_CLASSES),
        default=[],
        metavar="CLASS",
        help="Return only values of this usage class (repeatable; one of "
        f"{', '.join(USAGE_CLASSES)}). Default: every value, each carrying "
        "its class.",
    )
    entity_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    entity_parser.set_defaults(func=cmd_entity)

    # entity rename (issue athenaeum#2488) — the sanctioned rename primitive,
    # nested under `entity` as a sub-action (dispatched from cmd_entity via
    # entity_target; see that function's docstring for why this does not
    # give the "rename" subparser its own set_defaults(func=...)).
    entity_sub = entity_parser.add_subparsers(dest="entity_target")
    rename_parser = entity_sub.add_parser(
        "rename",
        help="Rename a wiki page by uid: sets name:, records the previous "
        "name in aliases: (deduplicated), refreshes the recall index, and "
        "writes a provenance record. Dry-run by default; --apply writes.",
        description="Rename a wiki page by uid. Default is dry-run: prints the planned old-name -> "
        "new-name change (and, with --reslug, the file/slug move and inbound-wikilink "
        "rewrite count) without writing anything. --apply sets name:, appends the "
        "previous name to aliases: (deduplicated), rebuilds the recall index, and "
        "appends a provenance record (who/when/reason/old->new) to "
        "wiki/_rename_provenance.jsonl. The uid and file slug are left unchanged "
        "unless --reslug is given, in which case the file is renamed to the new slug "
        "and every inbound [[old-slug]] wikilink is rewritten to the new slug (the "
        "same rewrite the fold-into-existing merge write path uses). Idempotent: "
        "renaming to the CURRENT name is always a clean no-op (exit 0), whether or not "
        "the page was already renamed by an earlier call. Takes the run lock on "
        "--apply only.\n\nExit codes (mirroring athenaeum repair/decay-sweep/retire): "
        "0 - clean (uid unknown is NOT this — see below; a no-op rename, or --apply "
        "succeeded with no errors). 1 - error (unknown uid, empty --name, unparseable "
        "page, a --reslug target colliding with a different existing page). 2 - "
        "dry-run found a change that WOULD be applied (CI / sign-off signal). 75 "
        "(EXIT_LOCK_HELD) - --apply could not acquire the run lock.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rename_parser.add_argument(
        "--uid",
        required=True,
        help="The page's durable uid.",
    )
    rename_parser.add_argument(
        "--name",
        required=True,
        help="The new name: value. Equal to the page's CURRENT name is a "
        "no-op (idempotent rename).",
    )
    rename_parser.add_argument(
        "--reason",
        default="",
        help="Why this page is being renamed. Recorded verbatim in the "
        "provenance record (--apply only).",
    )
    rename_parser.add_argument(
        "--by",
        default=None,
        help="Who is authorizing the rename, recorded in the provenance "
        "record. Default: the OS user running this command "
        "(getpass.getuser()).",
    )
    rename_parser.add_argument(
        "--reslug",
        action="store_true",
        help="Also rename the file to the new slug and rewrite every "
        "inbound [[old-slug]] wikilink to the new slug. Default off: the "
        "uid and file slug are left unchanged and only name:/aliases: "
        "change.",
    )
    rename_parser.add_argument(
        "--drop-old-name",
        action="store_true",
        help="Do not keep the old name as an alias, and put the new one in its place in the "
        "headings. For a page named after a private address or number; use it with --reslug, "
        "because the file name has it too.",
    )
    rename_parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the rename. Without this flag the command is a dry-run "
        "that changes nothing.",
    )
    rename_parser.add_argument(
        "--path",
        type=Path,
        # athenaeum#4046: a default here would replace a --path given to `entity`.
        default=argparse.SUPPRESS,
        help="Knowledge directory (default: ~/knowledge)",
    )
    rename_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory, used both for the single-uid resolution fast "
        "path and the recall-index rebuild after --apply "
        "(default: ~/.cache/athenaeum).",
    )
    rename_parser.add_argument(
        "--backend",
        choices=["fts5", "vector"],
        default=None,
        help="Override the recall index backend for the post-apply rebuild "
        "(default: read from athenaeum.yaml). --apply only.",
    )
    _add_lock_args(rename_parser)

    # query-topics command — LLM-based topic extraction for hook query rewriting
    query_topics_parser = subparsers.add_parser(
        "query-topics",
        help="Extract substantive search topics from a prompt (Haiku). "
        "Used by the UserPromptSubmit hook to rewrite queries before "
        "FTS5/vector search. Prints one topic per line to stdout; "
        "empty output means fall back to the caller's built-in extractor.",
    )
    query_topics_parser.add_argument(
        "prompt",
        type=str,
        help="The user's raw message.",
    )
    query_topics_parser.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="Seconds to wait for the LLM before giving up (default: 3.0)",
    )
    query_topics_parser.add_argument(
        "--knowledge-root",
        "--path",
        type=Path,
        default=None,
        help="Knowledge directory whose athenaeum.yaml supplies "
        "models.topic (default: ~/knowledge). "
        "--path is an alias, matching init/status/serve.",
    )
    query_topics_parser.set_defaults(func=cmd_query_topics)

    # stopwords command — print the canonical stopword list for shell hooks
    stopwords_parser = subparsers.add_parser(
        "stopwords",
        help="Print the stopword list (one word per line). "
        "Used by the example UserPromptSubmit hook's regex fallback "
        "to stay in sync with the FTS5 query filter.",
    )
    stopwords_parser.set_defaults(func=cmd_stopwords)

    # recall command — shell-accessible recall for validation harnesses
    # and operator debugging. Wraps the MCP `recall` tool so scripts and
    # `gh_wait_status.sh`-style tooling can exercise the same search path
    # without spinning up a Claude Code session.
    recall_parser = subparsers.add_parser(
        "recall",
        help="Search the wiki from the shell (one tab-separated hit per line)",
    )
    recall_parser.add_argument(
        "query",
        type=str,
        help="Search query string",
    )
    recall_parser.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="Maximum results to return (default: 5)",
    )
    recall_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    recall_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory (default: ~/.cache/athenaeum)",
    )
    recall_parser.add_argument(
        "--backend",
        choices=["keyword", "fts5", "vector"],
        default=None,
        help="Override configured backend (default: read from athenaeum.yaml)",
    )
    recall_parser.add_argument(
        "--include-sensitive",
        dest="include_sensitive",
        action="store_true",
        help="Also resolve each matching entity's SENSITIVE fields — contact data for a person, "
        "and whatever else the operator routes off-corpus for any other class. Appended to "
        "each hit line as tab-separated `field=value` pairs; a withheld field appears as "
        "`field=[redacted:N]` so withheld never looks like absent. Default off, and free when "
        "off: no excluded surface is scanned at all. The join runs strictly AFTER the "
        "temporal and recallable filters, so it can never widen what this command returns.",
    )
    recall_parser.add_argument(
        "--usage-class",
        action="append",
        choices=list(USAGE_CLASSES),
        default=[],
        metavar="CLASS",
        help="With --include-sensitive, return only sensitive values of this usage class "
        f"(repeatable; one of {', '.join(USAGE_CLASSES)}). Matches "
        "`entity --usage-class`. Default: every value.",
    )
    recall_parser.add_argument(
        "--as-of",
        dest="as_of",
        type=_iso_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="Temporal 'as-of' view. Return the wiki as it stood on this date — pages outside "
        "their [valid_from, valid_until] window then are excluded; a fact valid then but "
        "expired now is included. Builds a throwaway as-of index in a scratch cache dir "
        "(indexed backends) or filters at query time (keyword); the live index is untouched. "
        "Unset = today.",
    )
    recall_parser.add_argument(
        "--type",
        dest="type_filter",
        action="append",
        default=[],
        metavar="CLASS",
        help="Narrow to one or more entity classes (a page's `type:`), repeatable (OR semantics). "
        "Opaque, NOT validated against wiki/_schema/types.md — see the MCP `entity_schema` "
        "tool for the declared/observed registry. Unset = every class (default, unchanged "
        "behavior). An unrecognized value prints the deployment's known classes instead of a "
        "bare 'no results'.",
    )
    recall_parser.add_argument(
        "--json",
        dest="json",
        action="store_true",
        help="Print a free-text query's hits as one JSON array (one object per hit: score, "
        "filename, preview, uid, type, uncompiled) instead of tab-separated lines. A "
        "handle-shaped query already prints JSON and is unchanged. Sensitive fields "
        "(--include-sensitive) are not joined into the array.",
    )
    recall_parser.set_defaults(func=cmd_recall)

    # resolve-handles command — many handle lookups in one process (athenaeum#3786)
    resolve_handles_parser = subparsers.add_parser(
        "resolve-handles",
        help="Look up many handles (for example email addresses) in one process",
        description="Read one handle per line from a file or stdin and print one "
        "JSON object per handle, in input order: {\"input\": <the line>, "
        "\"resolution\": <object or null>}. `resolution` is exactly the JSON "
        "`athenaeum recall` prints for that handle on its own (resolved, uid, "
        "display_name, entity_class, reason, candidate_uids, contact_values, "
        "redactions, with_pii), or null when the line is not handle-shaped (for "
        "a bare token, one that matches no registry handle), where `recall` "
        "would run a similarity search instead. The contact and entity indexes "
        "are loaded once for the whole batch, not once per handle. Blank lines "
        "are skipped.",
    )
    resolve_handles_parser.add_argument(
        "--file",
        type=Path,
        default=None,
        help="Read handles from this file, one per line (default: stdin)",
    )
    resolve_handles_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    resolve_handles_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory (default: ~/.cache/athenaeum)",
    )
    resolve_handles_parser.add_argument(
        "--include-sensitive",
        dest="include_sensitive",
        action="store_true",
        help="Include each resolved entity's sensitive values (with their facts), as "
        "`recall --include-sensitive` does for one handle. Default off: each "
        "withheld field is reported as a redaction marker naming how many values "
        "exist, so withheld never looks like absent.",
    )
    resolve_handles_parser.add_argument(
        "--usage-class",
        action="append",
        choices=list(USAGE_CLASSES),
        default=[],
        metavar="CLASS",
        help="With --include-sensitive, return only sensitive values of this usage class "
        f"(repeatable; one of {', '.join(USAGE_CLASSES)}). Default: every value.",
    )
    resolve_handles_parser.set_defaults(func=cmd_resolve_handles)


def cmd_resolve_handles(args: argparse.Namespace) -> int:
    """Resolve many handles in one process — one JSON object per line.

    Issue athenaeum#3786. Each input line is answered by
    :func:`athenaeum.identity_resolution.resolve_handles`, which runs the same
    :func:`~athenaeum.identity_resolution.resolve_handle_query` that
    :func:`cmd_recall` runs for one handle, with the same
    ``--include-sensitive`` and ``--usage-class`` arguments, so each
    ``resolution`` equals what ``recall`` prints for that handle alone. The
    indexes are loaded once for the batch instead of once per process.
    """
    from athenaeum import identity_resolution, pii
    from athenaeum.storage import load_config, undeclared_vault_mappings, undeclared_vault_summary

    knowledge_root = local.probe(args.path.expanduser()).resolved
    wiki_root = knowledge_root / "wiki"

    if not local.probe(wiki_root).exists:
        print(f"Wiki directory not found: {wiki_root}", file=sys.stderr)
        return 1

    if args.file is not None:
        from athenaeum.storage import AccessDenied

        try:
            # The operator-named file, read through the storage seam.
            text = local.export(args.file).read().decode("utf-8")
        except (AccessDenied, local.LocalRefusal, BackendKeyError):
            raise
        except (OSError, UnicodeDecodeError) as exc:
            print(f"Cannot read handles from {args.file}: {exc}", file=sys.stderr)
            return 1
    else:
        text = sys.stdin.read()
    handles = [line.strip() for line in text.splitlines()]
    handles = [handle for handle in handles if handle]

    cfg = load_config(knowledge_root)
    # athenaeum#3305: this command used to honour the audience pin; a removed
    # access setting still set refuses it instead of widening the read.
    from athenaeum.config_core import (
        format_removed_access_refusal,
        removed_access_settings,
    )

    removed_access = removed_access_settings(cfg)
    if removed_access:
        print(format_removed_access_refusal(removed_access), file=sys.stderr)
        return 1
    _undeclared = undeclared_vault_mappings(cfg)
    if _undeclared:
        print(f"warning: {undeclared_vault_summary(_undeclared)}", file=sys.stderr)
    cache_dir = local.probe(resolve_cache_dir(args.cache_dir)).resolved
    # athenaeum#3919: the readers get the root's store (an invalid storage configuration
    # stops a read-only command too, athenaeum#4109).
    store = facade_for(knowledge_root, cfg)

    for handle, resolution in identity_resolution.resolve_handles(
        store,
        store,
        handles,
        config=cfg,
        with_pii=bool(getattr(args, "include_sensitive", False)),
        usage_classes=getattr(args, "usage_class", None) or None,
        cache_dir=cache_dir,
    ):
        print(
            json.dumps(
                {
                    "input": handle,
                    "resolution": None if resolution is None else resolution.to_dict(),
                },
                sort_keys=True,
                default=pii.json_date_default,
            )
        )
    return 0


def cmd_recall(args: argparse.Namespace) -> int:
    """Shell-accessible recall — prints one tab-separated hit per line.

    Output format per line: ``<score>\\t<filename>\\t<preview>``, where
    ``<preview>`` is the first 80 chars of the wiki page body (post
    frontmatter), newlines collapsed to spaces. Used by validation
    harnesses and operator debugging scripts that can't rely on an MCP
    session. Reads ``search_backend`` + extra intake roots from
    ``athenaeum.yaml`` the same way ``serve`` and ``reindex`` do,
    so results match what the MCP ``recall`` tool would return.

    **``--include-sensitive`` (issues athenaeum#885/#886) re-derives the layer ordering
    HERE, deliberately.** This function is a SECOND implementation of the same
    read: it constructs its own backend and its own
    ``storage_policy_configured`` / ``is_recallable`` drops rather than calling
    ``recall_service.recall_search``. So the flag is not plumbing over athenaeum#885's
    change — the guarantee that the excluded join happens strictly AFTER every
    filter has to hold in this function's own control flow, and is asserted by
    this command's own layer-ordering tests rather than by athenaeum#885's
    (which do not cover this code path at all). The join is placed after the
    athenaeum#308 temporal drop and the athenaeum#532
    ``recallable`` drop — immediately before the line is printed, which is the
    only position from which it cannot widen the output.

    **A handle-shaped query (issue athenaeum#907) prints one JSON document
    instead of tab-separated lines** — the same
    ``athenaeum.identity_resolution.resolve_handle_query`` call the MCP
    ``recall`` tool makes, so the two entry points never drift. Detection is a
    complete no-op for an ordinary query: the tab-separated output below is
    unaffected by this branch existing.

    **``--json`` (issue athenaeum#3317) changes only the free-text path**: it
    prints one JSON array, one object per surviving hit (``score``,
    ``filename``, ``preview``, ``uid``, ``type``, ``uncompiled``), after the
    identical filters. Without the flag the output is byte-identical.
    """
    from athenaeum.models import (
        is_inactive_memory,
        parse_frontmatter,
    )
    from athenaeum.recall_settings import resolve_search_backend
    from athenaeum.search import get_backend
    from athenaeum.storage import is_recallable, load_config, storage_policy_configured

    knowledge_root = local.probe(args.path.expanduser()).resolved
    wiki_root = knowledge_root / "wiki"

    if not local.probe(wiki_root).exists:
        print(f"Wiki directory not found: {wiki_root}", file=sys.stderr)
        return 1

    cfg = load_config(knowledge_root)
    # athenaeum#3305: this command used to honour the audience pin; a removed
    # access setting still set refuses it instead of widening the read.
    from athenaeum.config_core import (
        format_removed_access_refusal,
        removed_access_settings,
    )

    removed_access = removed_access_settings(cfg)
    if removed_access:
        print(format_removed_access_refusal(removed_access), file=sys.stderr)
        return 1
    # athenaeum#3170: ordinary recall keeps running on undeclared vault data
    # and says so on stderr (configuration only; no file access).
    from athenaeum.storage import undeclared_vault_mappings, undeclared_vault_summary

    _undeclared = undeclared_vault_mappings(cfg)
    if _undeclared:
        print(f"warning: {undeclared_vault_summary(_undeclared)}", file=sys.stderr)
    # Issue athenaeum#2458: resolved through `resolve_search_backend` (yaml >
    # shipped default) so every recall surface answers on the same backend.
    backend_name = args.backend or resolve_search_backend(cfg)
    cache_dir = local.probe(resolve_cache_dir(args.cache_dir)).resolved
    from athenaeum.storage import resolve_indexed_surfaces

    indexed_roots = resolve_indexed_surfaces(knowledge_root, cfg)
    # athenaeum#3919: recall's readers get the root's store. An opened store refuses a
    # machine-local index inside its location, so a ``--cache-dir`` inside the knowledge
    # root is refused here with one line, as ``run`` and ``storage migrate`` refuse such
    # a cache dir (athenaeum#3680), instead of failing with a storage traceback.
    if cache_dir.is_relative_to(knowledge_root):
        print(
            f"error: `recall` cache dir {cache_dir} is inside the knowledge root "
            f"{knowledge_root}; the cache dir must be outside the knowledge root "
            "(pass --cache-dir or set ATHENAEUM_CACHE_DIR to a directory elsewhere).",
            file=sys.stderr,
        )
        return 1
    view_store = facade_for(knowledge_root, cfg)
    # A refused read is an error, not "nothing matched": the search below reads
    # nothing it is refused and would print an empty result with exit 0.
    refused = view_store.read_refusal()
    if refused is not None:
        from athenaeum.recall_service import read_refused_message

        print(read_refused_message(refused, local=True), file=sys.stderr)
        return 1

    # Issue athenaeum#532: enforce the storage-adapter ``recallable`` policy at render
    # only when a non-default storage policy is configured (strict no-op else).
    enforce_recallable = storage_policy_configured(cfg)

    # Issue athenaeum#907: a handle-shaped query answers by exact reverse
    # lookup, printed as one JSON document, rather than being sent through the
    # backend below. `resolve_handle_query` is a complete no-op — no lookup at
    # all — for a non-handle-shaped query, so the fallthrough below is
    # byte-identical to before this branch existed. Both `recall` entry
    # points (this one and the MCP tool) call the SAME resolver.
    from athenaeum import identity_resolution, pii

    include_sensitive = bool(getattr(args, "include_sensitive", False))
    handle_resolution = identity_resolution.resolve_handle_query(
        view_store,
        view_store,
        args.query,
        config=cfg,
        with_pii=include_sensitive,
        usage_classes=getattr(args, "usage_class", None) or None,
        cache_dir=cache_dir,
    )
    if handle_resolution is not None:
        # Issue athenaeum#1110: `contact_values[].source` can carry a raw
        # frontmatter/record value (including a bare YAML date) straight
        # through from `ContactClassification.source` — coerce it the same
        # way the MCP `recall` tool's mirror of this call does (issue
        # athenaeum#1002).
        print(
            json.dumps(
                handle_resolution.to_dict(),
                indent=2,
                sort_keys=True,
                default=pii.json_date_default,
            )
        )
        return 0

    try:
        backend = get_backend(backend_name)
    except KeyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    # Issue athenaeum#308: an as-of view queries the wiki as it stood on a past date.
    # Indexed backends (fts5/vector) filter at BUILD time, so we build a
    # THROWAWAY as-of index in a scratch cache dir and query that — the live
    # index at ``cache_dir`` is never touched. The keyword backend scans on
    # query and honors ``as_of`` directly; a scratch build is a cheap no-op for
    # it. ``as_of`` is passed to ``query`` too so keyword filters at query time.
    as_of = getattr(args, "as_of", None)
    query_cache = cache_dir
    if as_of is not None:
        # The index backends create this scratch directory when they build into it.
        query_cache = cache_dir / "_asof" / as_of.isoformat()
        try:
            backend.build_index(
                view_store,
                query_cache,
                indexed_roots=indexed_roots,
                as_of=as_of,
                config=cfg,
            )
        except ImportError as exc:
            print(f"As-of index build failed: {exc}", file=sys.stderr)
            return 1

    type_filter = getattr(args, "type_filter", None) or None

    try:
        hits = backend.query(
            args.query,
            query_cache,
            n=args.top_k,
            wiki_store=view_store,
            as_of=as_of,
            type_filter=type_filter,
        )
    except NotImplementedError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    from athenaeum.search import normalize_type_filter

    normalized_types = normalize_type_filter(type_filter)

    # Issue athenaeum#964: same "never a silent no-results" rule as the MCP `recall`
    # tool — an unrecognized `--type` value prints the deployment's actual
    # entity classes rather than leaving an empty hit list unexplained.
    if type_filter:
        from athenaeum.entity_schema import EntityTypesNotUtf8, resolve_entity_classes_cached

        # Issue athenaeum#1194: memoized. A one-shot CLI resolves once either
        # way; this keeps the CLI and the MCP server on the SAME entry point.
        try:
            known_names = {c.name for c in resolve_entity_classes_cached(view_store)}
            unrecognized = [t for t in (normalized_types or ()) if t not in known_names]
        except EntityTypesNotUtf8 as exc:
            unrecognized = []
            print(f"Note: the --type value was not checked: {exc}.", file=sys.stderr)
        if unrecognized:
            classes_str = ", ".join(sorted(known_names)) if known_names else "(none)"
            print(
                f"Note: --type value(s) {', '.join(unrecognized)} are not a "
                f"recognized entity class on this deployment. Known classes: "
                f"{classes_str}.",
                file=sys.stderr,
            )

    # Issue athenaeum#1967 (AC3) -- the operator ruling: an `access: personal`
    # page must be reachable BY NAME in default recall even when ranking
    # buried it past `--top-k` (AC1 traced the omission to the ranking
    # layer, not to any filter; see `find_personal_page_by_exact_name`'s
    # docstring).
    from athenaeum.search import find_personal_page_by_exact_name

    personal_rescue = find_personal_page_by_exact_name(
        args.query, query_cache, view_store
    )
    if personal_rescue is not None:
        rescue_filename, rescue_name, rescue_type = personal_rescue
        already_present = any(h[0] == rescue_filename for h in hits)
        type_ok = normalized_types is None or (
            rescue_type is not None and rescue_type in normalized_types
        )
        if not already_present and type_ok:
            rescue_score = hits[0][2] if hits else 0.0
            hits = [(rescue_filename, rescue_name, rescue_score), *hits]

    from athenaeum.recall_service import (
        drop_vanished_hits,
        hit_frontmatter,
        is_uncompiled_display_prefix,
        resolve_hit_path,
    )
    from athenaeum.search import promote_exact_name_hits

    hits = promote_exact_name_hits(
        hits,
        args.query,
        query_cache,
        functools.partial(hit_frontmatter, store=view_store, indexed_roots=indexed_roots),
        limit=args.top_k,
        types=normalized_types,
        config=cfg,
    )

    # Issue athenaeum#3090: never print a hit for a file that is gone (same
    # shared filter as the MCP `recall` tool).
    hits = drop_vanished_hits(hits, view_store, indexed_roots)

    # Issues athenaeum#885/#886: ONE index per surface class for the whole
    # command, shared across every hit — never one scan per hit. Each loads
    # lazily, so a class no hit resolves to costs nothing and a run without
    # --include-sensitive never touches this at all.
    excluded_indexes: dict[str, ExcludedRecordIndex] = {}
    printed_hits = 0
    json_mode = bool(getattr(args, "json", False))
    json_hits: list[dict[str, object]] = []
    if json_mode and include_sensitive:
        print(
            "Note: --json does not include sensitive fields; "
            "use `athenaeum entity --uid <uid> --include-sensitive`.",
            file=sys.stderr,
        )
    for filename, _name, score in hits:
        page_path, display_prefix = resolve_hit_path(filename, view_store, indexed_roots)
        preview = ""
        fm: dict[str, object] = {}
        readable = False
        if page_path is not None:
            try:
                raw_page = dir_view(page_path.parent).pages.read(page_path.name)
                if raw_page is None:
                    raise FileNotFoundError(page_path.name)
                text = raw_page.decode("utf-8")
                fm, body = parse_frontmatter(text)
                preview = " ".join(body.split())[:80]
                readable = True
            except (OSError, UnicodeDecodeError, BackendKeyError, local.LocalRefusal):
                pass
        # Issue athenaeum#308: temporal backstop — drop any hit outside its validity
        # window relative to ``as_of`` (default today), so the CLI output stays
        # consistent with the requested view regardless of backend build state.
        if readable and is_inactive_memory(fm, as_of):
            continue
        # Issue athenaeum#532 (H4): honor the storage-adapter ``recallable`` corpus
        # policy, matching the MCP ``recall`` tool. Only enforced when the
        # config defines a non-default storage policy — a strict no-op
        # otherwise. Fail-closed: an unreadable hit cannot have its class
        # verified, so it is withheld.
        if enforce_recallable and (
            not readable or not is_recallable(str(fm.get("type") or ""), cfg)
        ):
            continue
        # Issues athenaeum#885/#886: the excluded-field join, LAST — after the
        # as-of temporal drop and the `recallable` drop
        # above. This position is the guarantee: a hit any filter removed has
        # already `continue`d, so it never reaches an excluded-surface lookup
        # and the flag can never be used to probe for a record behind a page
        # this caller may not read. Skipped entirely (zero scans) when unset.
        excluded_suffix = ""
        if include_sensitive and not json_mode:
            excluded_suffix = _excluded_suffix_for_hit(
                page_path,
                fm,
                store=view_store,
                config=cfg,
                indexes=excluded_indexes,
                usage_classes=getattr(args, "usage_class", None) or None,
            )
        # Issue athenaeum#3043: mark a raw-intake hit exactly as the MCP tool
        # does, via the SAME predicate. Prefixed onto the preview column so the
        # tab-separated column count and the filename column are unchanged.
        uncompiled = is_uncompiled_display_prefix(display_prefix, indexed_roots)
        if uncompiled:
            preview = f"[uncompiled] {preview}".rstrip()
        if json_mode:
            # Issue athenaeum#3317: same hits, same filters, same rounding as the
            # tab-separated line; `uid`/`type` come from the frontmatter this
            # loop already read (null when the page has none).
            uid_value = fm.get("uid")
            type_value = fm.get("type")
            json_hits.append(
                {
                    "score": float(f"{score:.2f}"),
                    "filename": filename,
                    "preview": preview,
                    "uid": str(uid_value) if uid_value else None,
                    "type": str(type_value) if type_value else None,
                    "uncompiled": uncompiled,
                }
            )
            printed_hits += 1
            continue
        print(f"{score:.2f}\t{filename}\t{preview}{excluded_suffix}")
        printed_hits += 1

    if json_mode:
        print(json.dumps(json_hits, indent=2))

    # Issue athenaeum#3043: an empty result must not look like a broken
    # command. One line on stderr (stdout stays the pure tab-separated
    # contract that hooks and harnesses parse; empty stdout is unchanged).
    # Exit code stays 0.
    if printed_hits == 0:
        if _recall_index_unusable(backend_name, query_cache, view_store):
            print(
                "No results: the search index is missing or empty. "
                "Run `athenaeum doctor` to diagnose.",
                file=sys.stderr,
            )
        else:
            print("No results: nothing matched that query.", file=sys.stderr)

    return 0


def _recall_index_unusable(
    backend_name: str,
    cache_dir: Path,
    store: StorageFacade,
) -> bool:
    """True when the recall index for *backend_name* is missing or empty.

    ``fts5`` needs its DB file, ``vector`` its vector directory; ``keyword``
    scans the wiki on query, so it is "empty" only when the wiki holds no
    pages. An existing-but-empty fts5/vector index is also reported.
    """
    wiki_dir = store.directory("wiki")
    from athenaeum import search

    if backend_name == "keyword":
        return not dir_view(wiki_dir).pages.list(hidden=True)
    if backend_name == "fts5":
        if not local.probe(cache_dir / search._DB_NAME).is_file:
            return True
        import sqlite3

        try:
            conn = local.sqlite("wiki_index", cache_dir=cache_dir, read_only=True)
            try:
                return conn.execute("SELECT count(*) FROM wiki").fetchone()[0] == 0
            finally:
                conn.close()
        except (sqlite3.Error, FileNotFoundError):
            return True
    vectors = local.dir_info("wiki_vectors", cache_dir=cache_dir)
    return not vectors.exists or vectors.empty


def _excluded_suffix_for_hit(
    page_path: Path | None,
    fm: dict[str, object],
    *,
    store: StorageFacade,
    config: dict[str, object] | None,
    indexes: dict[str, "ExcludedRecordIndex"],
    usage_classes: list[str] | None,
) -> str:
    """One hit's excluded fields as tab-separated ``field=value`` pairs, or ``""``.

    The CLI rendering of the same join the MCP ``recall`` tool performs
    (issues athenaeum#885/#886), reusing athenaeum#883's public, ``EntityIndex``-free
    assembly seam — this caller already holds the hit's fresh frontmatter, so
    rebuilding an ``EntityIndex`` here would be a defect, not an optimization
    detail.

    Returns the empty string — never an error — whenever there is nothing to
    say: no readable page, no ``uid``, a page class whose mapped surface class
    is not actually excluded, or no matching record. A WITHHELD field renders
    as ``field=[redacted:N]`` rather than vanishing, so withheld and absent
    stay distinguishable on the shell surface too.
    """
    from athenaeum import pii
    from athenaeum.storage import is_excluded

    if page_path is None:
        return ""
    uid = str(fm.get("uid") or "").strip()
    if not uid:
        return ""

    surface_class = storage.surface_class_for_page_class(str(fm.get("type") or ""), config)
    # The gate, before any join: a class whose mapped surface is NOT excluded
    # resolves to the default wiki adapter, and joining there would scan the
    # wiki root as if it were the excluded store.
    if not surface_class or not is_excluded(surface_class, config):
        return ""

    index = indexes.get(surface_class)
    if index is None:
        index = pii.ExcludedRecordIndex(
            storage.records_root_for_read(store, config, surface_class=surface_class)
        )
        indexes[surface_class] = index

    record_path = index.by_uid(uid)
    if record_path is None:
        return ""

    fields, redactions, _ = pii.assemble_excluded_read(
        page_path,
        fm,
        pii.read_bounce_record(record_path),
        surface_class=surface_class,
        config=config,
        include_excluded=True,
        usage_classes=usage_classes,
    )
    parts = [f"{name}={','.join(values)}" for name, values in fields.items()]
    parts += [f"{m.field}=[redacted:{m.value_count}]" for m in redactions]
    return "".join(f"\t{part}" for part in parts)


def cmd_entity(args: argparse.Namespace) -> int:
    """One-call entity read by uid, for ANY entity class (issue athenaeum#886).

    The generic form of the former ``person`` command (removed in
    athenaeum#888), printing the SAME JSON object shape
    (``pii.EntityRead.to_dict()``) to stdout. With ``--include-sensitive`` unset
    (the default), withheld fields carry a redaction marker instead of the
    value; an entity with no excluded record at all prints the page with no
    markers — not an error.

    ``--class`` names the page's ``type:`` and selects which excluded SURFACE
    is read (a ``person`` page's record lives on the ``pii`` surface); the page
    itself is resolved by uid whatever its type. It defaults to ``person`` so
    the command is useful without knowing the mapping.

    Exit codes (issue athenaeum#1270): 0 on success; ``EXIT_NOT_FOUND`` (1) when
    the uid does not resolve to a page at all; ``EXIT_INTERNAL_ERROR`` (70) when
    the uid DOES resolve but something else in the read/serialize path fails
    (e.g. an unserializable frontmatter value) — distinct codes so a caller
    keying off the exit status (a downstream contact-sync script's ``read_person()`` is
    one) can tell "this person doesn't exist" from "this person exists but the
    read broke" instead of collapsing both to the same signal.

    ``entity rename`` (issue athenaeum#2488) is a nested sub-action dispatched
    from here exactly like ``athenaeum decisions``/``athenaeum dedupe`` dispatch
    their own verbs internally (``entity_target`` mirrors ``decisions_target``/
    ``dedupe_target``) — chosen over a per-subparser ``set_defaults(func=...)``
    override because no other nested-subparser command in this codebase relies
    on that argparse mechanic; every one of them (``axiom``, ``decisions``,
    ``dedupe``) uses a single dispatcher function reading the sub-target
    attribute instead, so this follows the same, already-exercised shape. A
    bare ``athenaeum entity --uid X`` (no sub-action token) leaves
    ``entity_target`` unset (``None``), so every pre-existing invocation of
    this command is byte-for-byte unaffected.
    """
    if getattr(args, "entity_target", None) == "rename":
        return cmd_entity_rename(args)
    if not args.uid:
        # --uid is no longer `required=True` at the argparse level (issue
        # athenaeum#2488's "rename" sub-action needs its own independent
        # --uid; see entity_parser's --uid registration above) — enforced
        # here instead, for this (read) mode only. Usage-error code `2`,
        # matching this doc's "`2` as a usage error" dispatcher convention.
        print(
            "athenaeum entity: error: the following arguments are required: --uid",
            file=sys.stderr,
        )
        return 2

    return _read_entity_to_stdout(
        args.path,
        args.uid,
        page_class=args.entity_class,
        include_excluded=bool(getattr(args, "include_sensitive", False)),
        usage_classes=args.usage_class or None,
        not_found_label="entity",
    )


def cmd_entity_rename(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum entity rename`` (issue athenaeum#2488).

    Exit codes (mirroring ``athenaeum repair``/``decay-sweep``/``retire-pages``'s
    "0/1/2 dry-run/apply ternary" — see ``docs/reference/exit-codes.md``'s
    "Dry-run/apply commands" convention):

        0 - a no-op rename (the page already carries *new_name*), OR
            ``--apply`` succeeded with no errors.
        1 - an error (unknown uid, empty --name, unparseable page, a
            --reslug target colliding with a different existing page).
        2 - dry-run found a change that WOULD be applied.
        75 (EXIT_LOCK_HELD) - ``--apply`` could not acquire the run lock.
    """
    import getpass

    from athenaeum.entity_rename import apply_rename, build_rename_preview, pages_linking_to
    from athenaeum.storage import load_config
    from athenaeum.wiki_index import rebuild_index

    knowledge_root = local.probe(args.path.expanduser()).resolved
    wiki_root = knowledge_root / "wiki"
    if not local.probe(wiki_root).is_dir:
        print(f"Wiki root not found: {wiki_root}", file=sys.stderr)
        return 1

    cache_dir = local.probe(resolve_cache_dir(args.cache_dir)).resolved

    preview = build_rename_preview(
        storage.facade_for(knowledge_root),
        args.uid,
        args.name,
        reslug=args.reslug,
        cache_dir=cache_dir,
        drop_old_name=args.drop_old_name,
    )
    if preview.error is not None:
        print(f"  ERR {preview.error}", file=sys.stderr)
        return 1

    if preview.noop:
        print(f"=== entity rename (NO-OP) ===\n  {args.uid}: already named {preview.new_name!r}")
        return 0

    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"=== entity rename ({mode}) ===")
    print(f"  uid:    {args.uid}")
    print(f"  name:   {preview.old_name!r} -> {preview.new_name!r}")
    if preview._cut:
        print(
            f"  note:   {preview._cut} value(s) a privacy rule flags were left out of the name. "
            "List a public one in wiki/_pii-allowlist.yml first."
        )
    if args.drop_old_name:
        print("  alias:  none; the old name leaves the aliases and the headings")
    else:
        print(f"  alias:  {preview.old_name!r} will be added to aliases: (deduplicated)")
    if preview._old_cut and not (args.drop_old_name and args.reslug):
        print(
            f"  note:   the old name has {preview._old_cut} value(s) a privacy rule flags. It "
            "stays as an alias, in the heading and in the file name. Add --drop-old-name "
            "--reslug to leave it out of all of them."
        )
    if preview.reslug and preview.new_slug != preview.old_slug and preview.new_page_path:
        print(
            f"  reslug: {preview.page_path.name} -> {preview.new_page_path.name} "
            "(inbound [[wikilinks]] will be rewritten)"
        )

    if not args.apply:
        print("\nDry-run — nothing written. Re-run with --apply to write.")
        return 2

    cfg = load_config(knowledge_root)

    lock = _acquire_or_exit(storage.facade_for(knowledge_root), args, cfg)
    if isinstance(lock, int):
        return lock
    # athenaeum#3855: the page rename and its provenance record run under the store.
    store = facade_for(knowledge_root, cfg)
    try:
        by = (getattr(args, "by", None) or "").strip() or getpass.getuser()
        result = apply_rename(store, preview, by=by, reason=args.reason or "")
        print(
            f"\n  renamed {args.uid} -> {result.new_name!r}; aliases added: "
            f"{result.aliases_added or '[]'}"
        )
        if result.reslugged:
            print(f"  reslugged to {result.page_path.name}; {result.links_rewritten} "
                  "inbound-wikilink file(s) rewritten")
            if not args.drop_old_name:
                print("  markdown links to the old file stay as they are")
        if local.probe(wiki_root / "_index.md").is_file:  # it says each name and file
            rebuild_index(store, config=cfg)
        if args.drop_old_name and (linking := pages_linking_to(store, preview)):
            print(f"  {len(linking)} page(s) still link to it by the old name:")
            for name in linking:
                print(f"    {name}")
        if not result.provenance_written:
            print("  WARN provenance record was not written (see debug log)", file=sys.stderr)
        rebuild_recall_index(storage.facade_for(knowledge_root), cfg, args)
        return 0
    except storage.HeldPublicWrite as exc:  # athenaeum#4002: the old page is as it was
        print(f"error: {exc}", file=sys.stderr)
        if not args.drop_old_name:
            print("--drop-old-name leaves the old name out of the page", file=sys.stderr)
        return 1
    finally:
        lock.release()


def _read_entity_to_stdout(
    path: Path,
    uid: str,
    *,
    page_class: str,
    include_excluded: bool,
    usage_classes: list[str] | None,
    not_found_label: str,
) -> int:
    """Shared body of the ``entity`` command's read path (issue athenaeum#886).

    Its one caller today is :func:`cmd_entity`; it was extracted when the
    removed ``person`` command (athenaeum#888) shared this body, so that the
    two could not drift in what they print. ``not_found_label`` remains the
    only per-caller difference — the noun in the not-found message, which is
    presentation, never behaviour.
    """
    from athenaeum.pii import json_date_default, read_entity
    from athenaeum.storage import content_reader_for, facade_for, load_config

    knowledge_root = local.probe(path.expanduser()).resolved
    config = load_config(knowledge_root)

    result = read_entity(
        facade_for(knowledge_root),
        config,
        uid,
        reader=content_reader_for(knowledge_root, config),
        surface_class=storage.surface_class_for_page_class(page_class, config),
        include_excluded=include_excluded,
        usage_classes=usage_classes,
    )
    if result is None:
        print(f"Error: no {not_found_label} found for uid={uid!r}", file=sys.stderr)
        return EXIT_NOT_FOUND

    # Issue athenaeum#1270: the uid resolved (we're past the not-found check
    # above), so ANY failure from here on is "found it, then something broke"
    # — not "unknown uid". Keep that a distinct, non-1 exit code so a caller
    # keying off the exit status cannot mistake the two. The `json.dumps`
    # TypeError this issue was filed for (an unserializable frontmatter date,
    # issue athenaeum#1110) is the case on record, but the try/except is not
    # narrowed to that one exception type: the whole point is that the NEXT
    # unserializable type, or any other read-path failure, must not collapse
    # back to the same exit code as "not found".
    try:
        # Issue athenaeum#1110: `result.to_dict()["frontmatter"]` is the page's
        # RAW parsed frontmatter, which can carry a `datetime.date`/`datetime`
        # value straight from a bare YAML date — coerce it to ISO-8601 the same
        # way the MCP `entity`-equivalent tool's mirror of this call does (issue
        # athenaeum#1002), rather than letting `json.dumps` raise on it.
        entity_dict = result.to_dict()
        if include_excluded and isinstance(entity_dict.get("body"), str):
            # athenaeum#3163: the same flag resolves routed-value pointers in
            # the page body, as the MCP `read_entity` tool does.
            opened = facade_for(knowledge_root, config)
            entity_dict["body"] = opened.vault.read_page(
                entity_dict["body"], unredacted=True
            )
            entity_dict["frontmatter"] = opened.vault.read_fields(entity_dict.get("frontmatter"))
        payload = json.dumps(entity_dict, indent=2, default=json_date_default)
    except Exception as exc:  # noqa: BLE001 — deliberately broad, see docstring above
        print(
            f"Error: internal error reading {not_found_label} uid={uid!r}: {exc}",
            file=sys.stderr,
        )
        return EXIT_INTERNAL_ERROR
    print(payload)
    return 0


def cmd_stopwords(_args: argparse.Namespace) -> int:
    """Print the canonical stopword list, one word per line, sorted."""
    from athenaeum.search import STOPWORDS

    for word in STOPWORDS:
        print(word)
    return 0


def cmd_query_topics(args: argparse.Namespace) -> int:
    """Print extracted topics, one per line. Empty output = fall back."""
    from athenaeum.query_topics import extract_topics
    from athenaeum.storage import load_config

    # Issue athenaeum#232: load the operator's yaml so ``models.topic`` reaches the
    # call. --knowledge-root covers non-default roots; when omitted,
    # load_config falls back to ~/knowledge.
    knowledge_root = (
        local.probe(args.knowledge_root.expanduser()).resolved
        if args.knowledge_root is not None
        else None
    )
    config = load_config(knowledge_root)
    # athenaeum#3919: no store is handed on. The spend ledger is
    # ``<cache_dir>/spend.jsonl`` with or without one (athenaeum#1601), so a store made
    # from ``<root>/wiki`` changed nothing, and this per-prompt hook path opens none.
    for topic in extract_topics(args.prompt, timeout=args.timeout, config=config):
        print(topic)
    return 0


def cmd_test_mcp(args: argparse.Namespace) -> int:
    """Smoke-test the MCP remember/recall round-trip without a live session.

    MCP tools are only callable from within a running Claude Code session
    (the tool list is established at session start). This command exercises
    the underlying functions directly against a synthetic knowledge dir so
    users can verify their athenaeum install works before relying on it.

    Steps:
      1. remember_write  — appends a test observation to raw/
      2. recall_search   — keyword search against a seeded wiki page
      3. create_server   — verifies FastMCP is importable and the server
                           factory returns a configured instance
    """
    from athenaeum.recall_service import recall_search
    from athenaeum.remember import remember_write

    scratch = local.temp(prefix="athenaeum-test-mcp-", keep=args.keep)
    tmp_root = scratch.path
    # athenaeum#3850: the scratch directory is a throwaway knowledge root; hold a store on
    # it for the command so the writes below (and remember_write's) resolve to it.
    store = facade_for(tmp_root)
    scratch_files = dir_view(tmp_root)
    scratch_files.ensure_dir("raw")
    scratch_files.ensure_dir("wiki")
    raw_root = tmp_root / "raw"

    scratch_files.pages.put(
        "wiki/test-page.md",
        (
            "---\n"
            "name: Athenaeum Test Page\n"
            "tags: [smoke-test]\n"
            "description: Seeded page used by `athenaeum test-mcp` to exercise recall.\n"
            "---\n\n"
            "This page contains the keyword ATHENAEUMSMOKETEST for recall verification.\n"
        ).encode("utf-8"),
    )

    passed: list[str] = []
    failed: list[tuple[str, str]] = []

    def _record(name: str, ok: bool, detail: str = "") -> None:
        if ok:
            passed.append(name)
            print(f"  PASS  {name}")
        else:
            failed.append((name, detail))
            print(f"  FAIL  {name}: {detail}", file=sys.stderr)

    print(f"Testing athenaeum MCP setup (temp dir: {tmp_root})")

    try:
        result = remember_write(
            store,
            "Smoke test observation from `athenaeum test-mcp`.",
            source="test-mcp",
            # Declare per-claim provenance so the smoke test itself doesn't
            # trip the issue-athenaeum#90 "no `sources` supplied" warning.
            sources="cli:athenaeum-test-mcp",
        )
        written = dir_view(raw_root).files.list("test-mcp/", recursive=False, pattern="*.md")
        ok = result.startswith("Saved to ") and len(written) == 1
        _record("remember_write", ok, f"unexpected result: {result!r}")

        result = recall_search(store, "ATHENAEUMSMOKETEST", top_k=3)
        ok = "Athenaeum Test Page" in result
        _record("recall_search (keyword)", ok, f"no match in: {result[:200]!r}")

        try:
            from athenaeum.mcp_server import create_server

            server = create_server(store)
            ok = server is not None and hasattr(server, "run")
            _record("create_server (FastMCP)", ok, "factory returned unusable object")
        except ImportError as exc:
            _record(
                "create_server (FastMCP)",
                False,
                f"FastMCP not installed: {exc}. Install with: pip install athenaeum[mcp]",
            )
    finally:
        if args.keep:
            print(f"\nTemp dir preserved at: {tmp_root}")
        scratch.close()

    print(f"\n{len(passed)} passed, {len(failed)} failed")
    return 0 if not failed else 1
