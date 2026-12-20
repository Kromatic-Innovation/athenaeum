# SPDX-License-Identifier: Apache-2.0
"""One-time migration of existing fold tombstones and archived merge blocks (athenaeum#3619).

New folds already keep only the redirect stub in the tree (:mod:`athenaeum.fold_bodies`)
and new archived merge blocks carry no draft body
(:func:`athenaeum.pending_merges.strip_draft_bodies`). This module brings the data written
before that into line:

* a **tombstone** (a fold's source page, ``status: folded`` / ``folded_into``) that still
  holds a body: the whole page is copied to the shared undo area, then the page is
  rewritten as the redirect stub (same frontmatter, empty body, plus the entry id under
  ``fold_body_undo`` and ``fold_body_migrated: true``);
* an **archived merge block** in ``_pending_merges_archive.md`` that still holds a
  ``**Draft**:`` body: the archive file is copied to the undo area once, then each block's
  draft is replaced by a ``**Draft stripped**: undo <id>`` line. Everything else in the
  block, the decision fields included, is kept byte for byte.

Three modes, the first two of which change nothing in the way of content:

* :func:`plan_migration` (dry run): lists every tombstone and archive block it would
  change, with counts, and a **fingerprint** of exactly that set. Writes nothing.
* :func:`apply_migration`: refuses unless it is given the fingerprint of a dry run of the
  same store in its present state, and refuses, before it strips anything, when the undo
  area cannot be written. Every copy is written first, then the stripping starts.
* :func:`restore_migration`: within the undo window, writes every body the migration
  stripped back from the undo area. After the window the entries are gone and recovery is
  through the storage medium.

The "a dry run came first" guard is a fingerprint the dry run prints and the apply must
repeat, rather than a record in the cache directory: it needs no new machine-local file,
and it also proves the store did not change between the dry run and the apply.

Layering: routines tier.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.fold_bodies import (
    FOLD_BODY_MIGRATED_FIELD,
    FOLD_BODY_UNDO_FIELD,
    FoldBodyAgedOut,
    FoldBodyUndoError,
    restore_page,
    stash_page,
    stub_meta,
)
from athenaeum.models import (
    is_retired,
    is_tombstone,
    parse_frontmatter,
    render_frontmatter,
)
from athenaeum.pending_merges import _split_blocks, strip_draft_bodies
from athenaeum.prior_rulings import ARCHIVE_FILENAME
from athenaeum.storage import BackendKeyError, ConflictError, dir_view, local, undo_operation

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

ARCHIVE_NAME = ARCHIVE_FILENAME

#: The line that takes the place of a stripped draft in an archived block.
DRAFT_STRIPPED_PREFIX = "**Draft stripped**: undo "
# The id is checked by the undo area itself on restore; the marker only finds it.
_MARKER_RE = re.compile(r"^\*\*Draft stripped\*\*: undo (\d{15}-[0-9a-f]+)\s*$", re.M)

_READ_ERRORS = (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError)


class MigrationRefused(Exception):
    """A guard tripped; nothing was changed."""


@dataclass
class Plan:
    """What a migration pass would change."""

    #: Page file names of fold tombstones that still hold a body.
    tombstones: list[str] = field(default_factory=list)
    #: Headers of the archived merge blocks that still hold a draft body.
    archive_blocks: list[str] = field(default_factory=list)
    fingerprint: str = ""

    @property
    def total(self) -> int:
        return len(self.tombstones) + len(self.archive_blocks)


@dataclass
class ApplyReport:
    tombstones_stripped: int = 0
    archive_blocks_stripped: int = 0
    skipped_changed: list[str] = field(default_factory=list)


@dataclass
class RestoreReport:
    tombstones_restored: int = 0
    archive_blocks_restored: int = 0
    aged_out: list[str] = field(default_factory=list)
    unmatched_blocks: int = 0


def _is_fold_tombstone(meta: dict[str, Any]) -> bool:
    return is_tombstone(meta) and not is_retired(meta)


def _page_names(store: StorageFacade, *, location: str | None = None) -> list[str]:
    wiki_path = store.directory("wiki", location=location)
    view = dir_view(wiki_path)
    if not view.present():
        return []
    return sorted(
        m.key.name
        for m in view.pages.list(hidden=True)
        if "/" not in m.key.name and not m.key.name.startswith("_")
    )


def _read_page(
    store: StorageFacade, name: str, *, location: str | None = None
) -> tuple[str, str | None] | None:
    wiki_path = store.directory("wiki", location=location)
    view = dir_view(wiki_path)
    try:
        found = view.pages.meta(name)
        raw = view.pages.read(name)
        if found is None or raw is None:
            return None
        return raw.decode("utf-8"), found.version
    except _READ_ERRORS:
        return None


def _read_archive(
    store: StorageFacade, *, location: str | None = None
) -> tuple[str, str | None] | None:
    wiki_path = store.directory("wiki", location=location)
    view = dir_view(wiki_path)
    try:
        found = view.files.meta(ARCHIVE_NAME)
        raw = view.files.read(ARCHIVE_NAME)
        if found is None or raw is None:
            return None
        return raw.decode("utf-8"), found.version
    except _READ_ERRORS:
        return None


def _scan(
    store: StorageFacade, *, location: str | None = None
) -> tuple[list[tuple[str, str, str | None]], str | None, str | None]:
    """``([(name, text, version) of tombstones with a body], archive text, version)``."""
    wiki_path = store.directory("wiki", location=location)
    stubs: list[tuple[str, str, str | None]] = []
    for name in _page_names(store, location=location):
        page = _read_page(store, name, location=location)
        if page is None:
            continue
        text, version = page
        meta, body = parse_frontmatter(text)
        if not isinstance(meta, dict) or not _is_fold_tombstone(meta):
            continue
        if not body.strip():
            continue  # already a stub (or never had a body)
        stubs.append((name, text, version))
    archive = _read_archive(store, location=location)
    return stubs, (archive[0] if archive else None), (archive[1] if archive else None)


def _draft_blocks(archive_text: str) -> list[str]:
    return [b for b in _split_blocks(archive_text) if strip_draft_bodies(b)[1] > 0]


def _fingerprint(
    store: StorageFacade,
    stubs: list[tuple[str, str, str | None]],
    archive: str | None,
    *,
    location: str | None = None,
) -> str:
    wiki_path = store.directory("wiki", location=location)
    digest = hashlib.sha256()
    digest.update(str(local.probe(wiki_path).resolved).encode("utf-8") + b"\0")
    for name, text, _version in sorted(stubs):
        digest.update(b"tomb\0" + name.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(text.encode("utf-8")).digest())
    if archive is not None and _draft_blocks(archive):
        digest.update(b"archive\0" + hashlib.sha256(archive.encode("utf-8")).digest())
    return digest.hexdigest()[:32]


def plan_migration(store: StorageFacade, *, location: str | None = None) -> Plan:
    """Dry run: what a migration would change. Reads only."""
    wiki_path = store.directory("wiki", location=location)
    stubs, archive, _version = _scan(store, location=location)
    blocks: list[str] = []
    if archive is not None:
        for block in _draft_blocks(archive):
            blocks.append(block.splitlines()[0] if block.strip() else "(block)")
    return Plan(
        tombstones=[name for name, _t, _v in stubs],
        archive_blocks=blocks,
        fingerprint=_fingerprint(store, stubs, archive, location=location),
    )


# One undo copy per object this operation replaces: the explicit copy filed below is
# the operation's copy, so the storage layer does not file a second (athenaeum#3790).
@undo_operation()
def apply_migration(
    store: StorageFacade,
    *,
    fingerprint: str | None,
    cache_dir: Path | None = None,
    location: str | None = None,
) -> ApplyReport:
    """Copy each body to the undo area, then strip it. See the module docstring."""
    wiki_path = store.directory("wiki", location=location)
    stubs, archive, archive_version = _scan(store, location=location)
    if not fingerprint:
        raise MigrationRefused(
            "refusing to apply without a dry run of this store first: run "
            "`athenaeum fold-migrate --dry-run`, then pass its fingerprint with "
            "`--apply --fingerprint <fingerprint>`."
        )
    current = _fingerprint(store, stubs, archive, location=location)
    if fingerprint != current:
        raise MigrationRefused(
            "refusing to apply: the fingerprint is not that of a dry run of this store as it "
            "is now (the store changed since the dry run, or the fingerprint is from another "
            "store). Run `athenaeum fold-migrate --dry-run` again."
        )

    # Phase 1: every copy first. One that fails stops the migration before anything is
    # stripped (the undo area must be writable); entries already written age out.
    page_ids: dict[str, str] = {}
    archive_id: str | None = None
    try:
        for name, _text, _version in stubs:
            page_ids[name] = stash_page(store, wiki_path / name, cache_dir)
        if archive is not None and _draft_blocks(archive):
            archive_id = stash_page(
                store, wiki_path / ARCHIVE_NAME, cache_dir, namespace="queue"
            )
    except FoldBodyUndoError as exc:
        raise MigrationRefused(
            f"refusing to migrate: the undo area cannot be written ({exc}). Nothing was changed."
        ) from exc

    # Phase 2: strip. Each write replaces only the version that was planned.
    report = ApplyReport()
    view = dir_view(wiki_path)
    for name, text, version in stubs:
        meta, _body = parse_frontmatter(text)
        assert isinstance(meta, dict)
        stub = stub_meta(meta, page_ids[name])
        stub[FOLD_BODY_MIGRATED_FIELD] = True
        try:
            view.pages.put(name, render_frontmatter(stub).encode("utf-8"), expect=version)
        except ConflictError:
            report.skipped_changed.append(name)
            continue
        report.tombstones_stripped += 1
    if archive is not None and archive_id is not None:
        stripped, count = strip_draft_bodies(archive, marker=DRAFT_STRIPPED_PREFIX + archive_id)
        try:
            view.files.put(ARCHIVE_NAME, stripped.encode("utf-8"), expect=archive_version)
        except ConflictError:
            report.skipped_changed.append(ARCHIVE_NAME)
        else:
            report.archive_blocks_stripped = count
    return report


def _restore_archive(
    store: StorageFacade,
    cache_dir: Path | None,
    report: RestoreReport,
    *,
    location: str | None = None,
) -> None:
    wiki_path = store.directory("wiki", location=location)
    current = _read_archive(store, location=location)
    if current is None:
        return
    text, _version = current
    ids = sorted(set(_MARKER_RE.findall(text)))
    for undo_id in ids:
        now = _read_archive(store, location=location)
        if now is None:
            return
        before = now[0]
        try:
            restore_page(store, undo_id, cache_dir)
        except FoldBodyAgedOut:
            report.aged_out.append(f"{ARCHIVE_NAME} (undo {undo_id})")
            continue
        try:
            _merge_restored_archive(store, before, undo_id, report, location=location)
        except BaseException:
            # The snapshot just overwrote the archive. Put back what it held, so blocks
            # archived after the migration are never lost to an interrupted restore.
            dir_view(wiki_path).files.put(ARCHIVE_NAME, before.encode("utf-8"))
            raise


def _merge_restored_archive(
    store: StorageFacade,
    before: str,
    undo_id: str,
    report: RestoreReport,
    *,
    location: str | None = None,
) -> None:
    """Rebuild the archive: *before*, with each block stripped under *undo_id* put back.

    The archive file now holds the pre-migration snapshot. The rewrite is guarded by that
    snapshot's version, so a concurrent writer is never overwritten silently.
    """
    wiki_path = store.directory("wiki", location=location)
    after = _read_archive(store, location=location)
    pre_text = after[0] if after else ""
    after_version = after[1] if after else None
    originals: dict[str, list[str]] = {}
    for block in _split_blocks(pre_text):
        if strip_draft_bodies(block)[1] > 0:
            key, _ = strip_draft_bodies(block, marker=DRAFT_STRIPPED_PREFIX + undo_id)
            originals.setdefault(key, []).append(block)
    merged: list[str] = []
    for block in _split_blocks(before):
        queue = originals.get(block)
        if queue:
            merged.append(queue.pop(0))
            report.archive_blocks_restored += 1
        else:
            if _MARKER_RE.search(block):
                report.unmatched_blocks += 1
            merged.append(block)
    rebuilt = "# Archived Merges\n\n" + "\n\n---\n\n".join(merged) + "\n"
    dir_view(wiki_path).files.put(
        ARCHIVE_NAME, rebuilt.encode("utf-8"), expect=after_version
    )


def restore_migration(
    store: StorageFacade,
    *,
    cache_dir: Path | None = None,
    location: str | None = None,
) -> RestoreReport:
    """Write every body the migration stripped back from the undo area."""
    wiki_path = store.directory("wiki", location=location)
    report = RestoreReport()
    for name in _page_names(store, location=location):
        page = _read_page(store, name, location=location)
        if page is None:
            continue
        meta, body = parse_frontmatter(page[0])
        if not isinstance(meta, dict) or not meta.get(FOLD_BODY_MIGRATED_FIELD):
            continue
        undo_id = meta.get(FOLD_BODY_UNDO_FIELD)
        if not isinstance(undo_id, str) or body.strip():
            continue
        try:
            restore_page(store, undo_id, cache_dir)
        except FoldBodyAgedOut:
            report.aged_out.append(f"{name} (undo {undo_id})")
            continue
        # Only the body comes back from the undo area. The stub's frontmatter as it is
        # now wins, so a repair made after the migration (a re-pointed ``folded_into``)
        # is kept rather than reverted to the pre-migration value.
        restored = _read_page(store, name, location=location)
        undo_fields = (FOLD_BODY_UNDO_FIELD, FOLD_BODY_MIGRATED_FIELD)
        kept = {k: v for k, v in meta.items() if k not in undo_fields}
        restored_meta, restored_body = (
            parse_frontmatter(restored[0]) if restored is not None else ({}, "")
        )
        if restored is not None and restored_meta != kept:
            dir_view(wiki_path).pages.put(
                name,
                (render_frontmatter(kept) + restored_body).encode("utf-8"),
                expect=restored[1],
            )
        report.tombstones_restored += 1
    _restore_archive(store, cache_dir, report, location=location)
    return report


__all__ = [
    "ARCHIVE_NAME",
    "DRAFT_STRIPPED_PREFIX",
    "ApplyReport",
    "MigrationRefused",
    "Plan",
    "RestoreReport",
    "apply_migration",
    "plan_migration",
    "restore_migration",
]
