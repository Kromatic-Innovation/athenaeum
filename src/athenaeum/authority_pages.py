# SPDX-License-Identifier: Apache-2.0
"""Wiki pages checked against the authority manifest (issue athenaeum#426).

:mod:`athenaeum.authority` holds the manifest, the duplicate lookup and the
pointer-stub text, all pure of page reads. This module reads the pages: the scan for
pages that duplicate a live source, and the conversion of one stored page
(athenaeum#3353).

Layering: tier 4, records.
"""

from __future__ import annotations

from pathlib import Path

from athenaeum import storage
from athenaeum.authority import (
    AuthorityManifest,
    AuthoritySource,
    DuplicateMatch,
    convert_to_pointer_stub,
    decode_text,
    is_pointer_stub,
    match_duplicate,
)
from athenaeum.models import parse_frontmatter
from athenaeum.storage import local as _local_storage


def find_duplicates_in_wiki(
    store: storage.StorageFacade,
    manifest: AuthorityManifest,
) -> list[DuplicateMatch]:
    """Scan ``wiki/*.md`` (top-level, non-underscore-prefixed) for duplicates.

    READ-ONLY — never mutates a page. Mirrors the shallow, top-level scan
    :func:`athenaeum.wiki_dedupe.discover_wiki_dedupe_candidates` uses (no
    subdirectory recursion, ``_``-prefixed sidecars excluded). Pages already
    converted to a pointer stub (``pointer_stub: true``) are skipped — a stub
    trivially "matches" its own pointed-at topic but is not a fresh duplicate
    needing conversion. Returns matches sorted by filename for deterministic
    output (the CLI lint's contract).
    """
    wiki_dir = store.directory("wiki")
    if not _local_storage.probe(wiki_dir).is_dir:
        return []
    index = manifest.topic_index()
    matches: list[DuplicateMatch] = []
    view = storage.dir_view(wiki_dir)
    top_level = sorted(
        m.key.name for m in view.pages.list(hidden=True) if "/" not in m.key.name
    )
    for name in top_level:
        path = wiki_dir / name
        try:
            raw = view.pages.read(name)
            if raw is None:
                continue
            text = decode_text(raw)
        except (
            OSError,
            UnicodeDecodeError,
            _local_storage.LocalRefusal,
            storage.BackendKeyError,
        ):
            continue
        meta, _body = parse_frontmatter(text)
        if not isinstance(meta, dict) or not meta:
            continue
        if is_pointer_stub(meta):
            continue
        match = match_duplicate(meta, index)
        if match is None:
            continue
        source, matched_topic = match
        matches.append(
            DuplicateMatch(page_path=path, matched_topic=matched_topic, source=source)
        )
    return matches


def convert_page_to_pointer_stub(
    page_path: Path,
    source: AuthoritySource,
    *,
    title: str | None = None,
) -> str:
    """Read *page_path*, convert it to a pointer stub, and return the new text.

    Does NOT write the file — callers decide when/whether to persist
    (mirrors the read/transform/write split every other mutating helper in
    this codebase uses, e.g. :mod:`athenaeum.repair`). Library-callable
    convenience so a caller doesn't have to hand-roll the read step.
    """
    raw = storage.read_file(page_path)
    if raw is None:
        raise FileNotFoundError(f"no such page: {page_path}")
    text = decode_text(raw)
    return convert_to_pointer_stub(text, source, title=title)
