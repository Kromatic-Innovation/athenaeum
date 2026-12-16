# SPDX-License-Identifier: Apache-2.0
"""``athenaeum authority {lint,convert}`` — authority manifest CLI (issue athenaeum#426).

Mirrors ``athenaeum decisions`` in shape: a thin CLI
dispatcher over library functions in :mod:`athenaeum.authority`, no logic of
its own.

Two subcommands:

- ``lint``     scan ``wiki/*.md`` for pages that duplicate a manifest-listed
                 authoritative source. READ-ONLY — never mutates a page,
                 regardless of flags (there is no ``--apply`` on ``lint``).
- ``convert``  convert ONE duplicating page (by path) into a one-line
                 pointer stub. Default is dry-run (prints the would-be
                 result); ``--apply`` writes it. Never runs over the whole
                 corpus — issue athenaeum#426 is explicit that converting the live
                 corpus is a separate operator task (athenaeum#437); this CLI only
                 ever touches the single ``--page`` path given.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — this
is where a NEW subcommand goes, not inline in ``cli.py``'s ``main()``. This
module may import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry point, kept lazy/local to keep top-level import cost
down.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum._cli_shared import _resolve_knowledge_root
from athenaeum.authority import (
    AuthorityManifestError,
    convert_page_to_pointer_stub,
    find_duplicates_in_wiki,
    load_authority_manifest,
)
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT, resolve_authority_manifest_path
from athenaeum.storage import (
    ConflictError,
    StorageConfigError,
    dir_view,
    facade_for,
    load_config,
)
from athenaeum.storage import local as _local_storage

#: Attempts the convert write makes (each re-reads and re-converts the page) before
#: a conflicting writer is reported.
_CONVERT_ATTEMPTS = 5


def _read_store(open_store: Callable[[], Any], fallback: Any) -> Any:
    """The store a read-only command hands its readers (athenaeum#3919).

    *open_store* opens the knowledge root's store, ``lambda: facade_for(root)``. When its
    storage configuration is invalid (``StorageConfigError``) *fallback* comes back: the
    path the command handed its readers before, which they resolve as before. A read-only
    command never opened a store, so an invalid configuration did not stop it.
    """
    try:
        return open_store()
    except StorageConfigError:
        return fallback


def _load_manifest_or_exit(
    store: storage.StoreArg, *, knowledge_root: storage.LegacyKnowledgeRoot = None
):
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    config = load_config(knowledge_dir)
    manifest_path = resolve_authority_manifest_path(knowledge_dir, config)
    try:
        return load_authority_manifest(manifest_path)
    except AuthorityManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None


def cmd_authority(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum authority {lint,convert}``."""
    sub = getattr(args, "authority_target", None)
    if sub == "lint":
        return _cmd_authority_lint(args)
    if sub == "convert":
        return _cmd_authority_convert(args)
    print("usage: athenaeum authority {lint,convert} [...]", file=sys.stderr)
    return 2


def _cmd_authority_lint(args: argparse.Namespace) -> int:
    """READ-ONLY: list wiki pages that duplicate a manifest-listed source.

    Never mutates ``wiki/`` — there is no write path in this branch at all
    (no lock is taken, no file is opened for writing). Exit codes mirror the
    repo convention for a "found something to review" dry-run report:
    0 - no duplicates found; 1 - a manifest error occurred; a non-zero exit
    is NOT used to signal "duplicates found" here (unlike ``auto-memory
    prune``'s dry-run) because ``lint`` is a routine read-only report, not a
    pre-apply confirmation gate.
    """
    knowledge_root = _resolve_knowledge_root(args)
    wiki_root = knowledge_root / "wiki"
    store = _read_store(lambda: facade_for(knowledge_root), knowledge_root)
    manifest = _load_manifest_or_exit(store)
    if manifest is None:
        return 1
    if not _local_storage.probe(wiki_root).is_dir:
        print(f"Wiki root not found: {wiki_root}", file=sys.stderr)
        return 1

    matches = find_duplicates_in_wiki(
        wiki_root if store is knowledge_root else store, manifest
    )

    if args.json:
        payload = [
            {
                "page": str(m.page_path),
                "matched_topic": m.matched_topic,
                "source_slug": m.source.slug,
                "source_location": m.source.location,
            }
            for m in matches
        ]
        sys.stdout.write(json.dumps(payload) + "\n")
        return 0

    if not matches:
        print("0 duplicates")
        return 0

    print(f"{len(matches)} duplicate(s):")
    for m in matches:
        print(
            f"  {m.page_path.name}: topic {m.matched_topic!r} owned by "
            f"{m.source.slug} ({m.source.location})"
        )
    return 0


def _cmd_authority_convert(args: argparse.Namespace) -> int:
    """Convert ONE page into a pointer stub for the given source slug.

    Default is dry-run (prints the converted text without writing);
    ``--apply`` writes it. Scoped to exactly the ``--page`` given — this
    command never walks the corpus (running the converter against the whole
    live corpus is operator task athenaeum#437, out of scope here).
    """
    knowledge_root = _resolve_knowledge_root(args)
    manifest = _load_manifest_or_exit(
        _read_store(lambda: facade_for(knowledge_root), knowledge_root)
    )
    if manifest is None:
        return 1

    page_path: Path = args.page
    if not _local_storage.probe(page_path).is_file:
        print(f"error: page not found: {page_path}", file=sys.stderr)
        return 1

    source = next((s for s in manifest.sources if s.slug == args.source_slug), None)
    if source is None:
        print(
            f"error: no authority-manifest source with slug {args.source_slug!r}",
            file=sys.stderr,
        )
        return 1

    if args.apply:
        # Open the store of the knowledge root so the write below is gated by it.
        facade_for(knowledge_root)
    files = dir_view(page_path.parent).files
    for _attempt in range(_CONVERT_ATTEMPTS):
        # The version is taken before the page is read, so the write below can only
        # replace the page that was converted; a conflict re-reads and re-converts.
        current = files.meta(page_path.name)
        new_text = convert_page_to_pointer_stub(page_path, source, title=args.title)

        if not args.apply:
            print(f"[DRY RUN] would convert {page_path} to:", file=sys.stderr)
            sys.stdout.write(new_text)
            return 0

        if current is None:
            print(f"error: page not found: {page_path}", file=sys.stderr)
            return 1
        try:
            files.put(page_path.name, new_text.encode("utf-8"), expect=current.version)
        except ConflictError:
            continue
        break
    else:
        print(f"error: {page_path} kept changing; not converted", file=sys.stderr)
        return 1
    print(f"converted {page_path} -> pointer stub ({source.slug})")
    return 0


def add_authority_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum authority`` and its two modes on ``subparsers``."""
    a_parser = subparsers.add_parser(
        "authority",
        help="Authority manifest: detect + convert memories that duplicate a live source (skill "
        "file, code path, config) into pointer stubs.",
    )
    a_parser.set_defaults(func=cmd_authority)
    a_sub = a_parser.add_subparsers(dest="authority_target")

    lint_p = a_sub.add_parser(
        "lint",
        help="List wiki pages that duplicate a manifest-listed authoritative "
        "source. READ-ONLY — never mutates wiki/.",
    )
    lint_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    lint_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )

    convert_p = a_sub.add_parser(
        "convert",
        help="Convert ONE page into a one-line pointer stub for a given manifest source. Default "
        "is dry-run; --apply writes the file. Scoped to a single --page; never walks the "
        "corpus.",
    )
    convert_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge), used to resolve "
        "the authority manifest.",
    )
    convert_p.add_argument(
        "--page",
        type=Path,
        required=True,
        help="Path to the wiki page to convert.",
    )
    convert_p.add_argument(
        "--source-slug",
        dest="source_slug",
        required=True,
        help="The manifest source slug this page duplicates.",
    )
    convert_p.add_argument(
        "--title",
        default=None,
        help="Override the stub's title (default: the page's frontmatter "
        "name).",
    )
    convert_p.add_argument(
        "--apply",
        action="store_true",
        help="Write the converted stub to --page. Without this flag, the "
        "command is a dry-run that prints the result to stdout.",
    )
