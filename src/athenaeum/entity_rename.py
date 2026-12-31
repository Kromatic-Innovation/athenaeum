# SPDX-License-Identifier: Apache-2.0
"""The page rename primitive (issue athenaeum#2488).

Before this module, the only way to fix a wrong or too-generic `name:` on a
wiki page was to hand-edit its frontmatter outside the librarian, which (a)
bypasses provenance — nothing records who renamed it, when, or why — (b)
risks a later compile re-deriving the old name, and (c) leaves inbound
`[[wikilinks]]`, the search index and any registry entries pointing at the
old name. This module is the sanctioned primitive that does all three
correctly: it sets `name:`, appends the previous name to `aliases:`
(deduplicated), optionally rewrites the file slug + inbound wikilinks
(`reslug=True`), and appends a durable provenance record.

**Reuse, not reimplementation.** The alias-union and inbound-wikilink-rewrite
mechanics are IDENTICAL to what the fold ("fold-into-existing" merge write
path, :mod:`athenaeum.merge_resolution`) already does when it folds a source
page's slug into a canonical page — :func:`athenaeum.merge_resolution.
add_aliases_to_frontmatter` and :func:`athenaeum.merge_resolution.
rewrite_inbound_wikilinks` are imported and called directly (the same
cross-module helper reuse :mod:`athenaeum.storage_migrate` already
does for its own name-is-an-email rename path — see that module's
``apply_name_email_rename`` for the precedent this mirrors).

**Why a rename is safe from a later compile reverting it (the issue's
sharpest acceptance criterion).** Every compile-time write path that can
touch an EXISTING page's frontmatter either (a) reads `existing_meta` off
disk and only adds/overrides OTHER keys (:func:`athenaeum.librarian.
tier0_handle_upsert`'s ``merged_meta = dict(existing_meta)``, :mod:`athenaeum.
tiers`'s tier-3 merge-into-existing path, both of which never assign
``meta["name"]`` at all), or (b) explicitly keeps the page's own `name:`
when a raw's differs (:mod:`athenaeum.structured_upsert`'s identity-key
guard, ``_IDENTITY_KEYS = STRUCTURED_UPSERT_PROTECTED_KEYS | {"name"}``).
Nothing in the compile pipeline re-derives `name:` from source text on an
existing page. A renamed page's `name:` therefore already survives a later
compile by construction; this module adds no new protection for that beyond
not itself being party to the bug — ``tests/test_entity_rename.py``'s
compile-does-not-revert case exercises :func:`athenaeum.librarian.
tier0_handle_upsert` (a real, deterministic, LLM-free compile path) against
a renamed page as the regression guard for this invariant.

Layering: L4 domain/pipeline (same tier as :mod:`athenaeum.merge_resolution`,
:mod:`athenaeum.retire_pages`, :mod:`athenaeum.storage_migrate` — all of
which this module is a sibling of). Imports :mod:`athenaeum.models` (L1),
:mod:`athenaeum.storage` (the page and ledger writes),
:mod:`athenaeum.entity_index_cache` (L2), and :mod:`athenaeum.merge_resolution`
(L4, same-layer — same-layer imports are allowed; see
``tests/test_layer_boundary.py`` and :mod:`athenaeum.retire_pages`'s own
docstring for the precedent).
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.clock import now_iso
from athenaeum.entity_index_cache import entity_index_for_uid, locate_entity_page
from athenaeum.models import (
    EntityIndex,
    aliases_of,
    parse_frontmatter,
    render_frontmatter,
    resolve_page_type,
    slugify,
)
from athenaeum.page_names import PublicName, public_name
from athenaeum.privacy_decide import UndecidedText
from athenaeum.storage import (
    ANY,
    AccessDenied,
    BackendKeyError,
    ConflictError,
    append_file,
    dir_view,
    load_config,
    local,
    read_file,
    require_writable_paths,
    shown_openly,
)

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

#: How many times :func:`apply_rename` re-plans against a fresh read of the page when a
#: concurrent writer changes it between the preview and the write.
_RENAME_ATTEMPTS = 5

#: Default provenance ledger filename, sibling to
#: :data:`athenaeum.merge_provenance.MERGE_PROVENANCE_FILENAME` but its own file —
#: a rename is not a merge and carries a different record shape (no
#: ``write_kind``/``source_paths`` fold semantics; it has ``old_name``/
#: ``new_name``/``by``/``reason`` instead).
RENAME_PROVENANCE_FILENAME = "_rename_provenance.jsonl"


@dataclass
class RenamePreview:
    """The computed effect of a rename, before any write happens.

    ``error`` non-``None`` means the rename cannot proceed at all (unknown
    uid, empty ``--name``, unreadable/unparseable page, or a ``--reslug``
    target that collides with a different existing page) — the caller
    should report it and stop. ``noop`` means the page's `name:` is ALREADY
    *new_name* — the rename is idempotent: nothing is written, no alias is
    added twice, no provenance record is appended on a repeat call with the
    same ``--name``.
    """

    uid: str
    page_path: Path
    old_name: str
    new_name: str
    noop: bool = False
    error: str | None = None
    reslug: bool = False
    old_slug: str = ""
    new_slug: str = ""
    new_page_path: Path | None = None
    aliases_to_add: list[str] = field(default_factory=list)
    rewritten_text: str = ""
    # The storage version of the page that ``rewritten_text`` was planned from. Set by
    # :func:`build_rename_preview` and not a constructor field (the signature is frozen):
    # :func:`apply_rename` writes only over that version. ``None`` for a hand-built preview.
    _source_version = None
    # How many flagged values were left out of the name that was asked for (athenaeum#4000).
    _cut = 0
    # How many are in the old name, and whether that one is left out of the page.
    _old_cut = 0
    # The old name as the log may have it.
    _old_shown = ""
    _drop = False


@dataclass
class RenameApplyResult:
    """What actually happened when a :class:`RenamePreview` was applied."""

    uid: str
    old_name: str
    new_name: str
    page_path: Path
    aliases_added: list[str] = field(default_factory=list)
    reslugged: bool = False
    links_rewritten: int = 0
    link_details: list[dict[str, str]] = field(default_factory=list)
    provenance_written: bool = False
    error: str | None = None


def resolve_rename_target(
    store: StorageFacade,
    uid: str,
    *,
    cache_dir: Path | None = None,
    indexes: list[EntityIndex] | None = None,
) -> Path | None:
    """Resolve *uid* to its entity page, or ``None`` (unknown uid).

    Thin wrapper over :func:`athenaeum.entity_index_cache.locate_entity_page`
    — the one shared single-uid resolver every other reader (``entity``,
    ``pii.read_entity``, the MCP ``entity_read`` tool) already uses, rather
    than a second uid->path lookup.

    A caller resolving many uids passes one list as *indexes* (without
    *cache_dir*): the first call puts the wiki's index in it and later calls
    reuse it (athenaeum#4353).
    """
    from athenaeum.storage import content_reader_for

    reader = content_reader_for(store.directory("wiki").parent)
    index = None
    if indexes is not None and cache_dir is None:
        if not indexes:
            indexes.append(entity_index_for_uid(store, uid, reader=reader))
        index = indexes[0]
    return locate_entity_page(
        store, uid, entity_index=index, cache_dir=cache_dir, reader=reader
    )


def default_rename_provenance_path(store: StorageFacade) -> Path:
    """Default provenance ledger path: ``<wiki_root>/_rename_provenance.jsonl``."""
    wiki_path = store.directory("wiki")
    return Path(wiki_path) / RENAME_PROVENANCE_FILENAME


def build_rename_preview(
    store: StorageFacade,
    uid: str,
    new_name: str,
    *,
    reslug: bool = False,
    cache_dir: Path | None = None,
    drop_old_name: bool = False,
) -> RenamePreview:
    """Compute what a rename of *uid* to *new_name* would do — pure, no writes.

    Idempotence (AC: "rename idempotence"): when the page's current `name:`
    already equals *new_name* (after stripping), this returns
    ``noop=True`` and nothing else is computed — a second identical rename
    call is always a clean no-op, whether or not the first call actually
    applied.
    """
    new_name = (new_name or "").strip()
    page_path = resolve_rename_target(store, uid, cache_dir=cache_dir)
    if page_path is None:
        return RenamePreview(
            uid=uid,
            page_path=Path(),
            old_name="",
            new_name=new_name,
            error=f"no page found for uid {uid!r}",
        )
    if not new_name:
        return RenamePreview(
            uid=uid,
            page_path=page_path,
            old_name="",
            new_name=new_name,
            error="--name must be non-empty",
        )

    try:
        # Version first, then the bytes: a change in between makes the write refuse.
        page_meta = _page_meta(page_path)
        raw = read_file(page_path)
        if raw is None:
            raise FileNotFoundError(f"[Errno 2] No such file or directory: {str(page_path)!r}")
        # Universal newlines, as ``Path.read_text`` returned the text.
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (local.LocalRefusal, AccessDenied, BackendKeyError):
        raise
    except OSError as exc:
        return RenamePreview(
            uid=uid,
            page_path=page_path,
            old_name="",
            new_name=new_name,
            error=f"could not read {page_path}: {exc}",
        )
    meta, body = parse_frontmatter(text)
    if not isinstance(meta, dict) or not meta:
        return RenamePreview(
            uid=uid,
            page_path=page_path,
            old_name="",
            new_name=new_name,
            error=f"{page_path.name} has no parseable frontmatter",
        )

    old_name = str(meta.get("name", "") or "").strip()
    count, old = 0, PublicName(old_name)
    if old_name != new_name:  # a page keeps the name it has

        def named(name: str) -> PublicName:
            return public_name(
                name,
                page_id=uid,
                store=store,
                config=load_config(store.directory()),
                page_type=resolve_page_type(meta) or None,
            )

        try:
            public = named(new_name)
            old = named(old_name)
        except UndecidedText as exc:
            return RenamePreview(
                uid=uid, page_path=page_path, old_name=old_name, new_name=new_name, error=str(exc)
            )
        new_name, count = public.name, public.count

    if old_name == new_name:
        return RenamePreview(
            uid=uid,
            page_path=page_path,
            old_name=old_name,
            new_name=new_name,
            noop=True,
        )

    aliases_to_add, rewritten_text = _rewrite_page(
        meta, body, old_name, new_name, drop=drop_old_name
    )

    old_slug = slugify(page_path.stem)
    new_slug = old_slug
    new_page_path = page_path
    if reslug:
        candidate_slug = slugify(new_name)
        if candidate_slug and candidate_slug != old_slug:
            new_slug = candidate_slug
            candidate_path = page_path.with_name(f"{new_slug}.md")
            if local.probe(candidate_path).exists and candidate_path != page_path:
                return RenamePreview(
                    uid=uid,
                    page_path=page_path,
                    old_name=old_name,
                    new_name=new_name,
                    error=(
                        f"--reslug target {candidate_path.name!r} already "
                        "exists as a different page — refusing to overwrite it"
                    ),
                )
            new_page_path = candidate_path

    preview = RenamePreview(
        uid=uid,
        page_path=page_path,
        old_name=old_name,
        new_name=new_name,
        noop=False,
        reslug=reslug,
        old_slug=old_slug,
        new_slug=new_slug,
        new_page_path=new_page_path,
        aliases_to_add=aliases_to_add,
        rewritten_text=rewritten_text,
    )
    preview._cut, preview._old_cut, preview._drop = count, old.count, drop_old_name
    preview._old_shown = old.name
    preview._source_version = None if page_meta is None else page_meta.version
    return preview


def _page_meta(path: Path) -> Any:
    """Version, size and time of the page at *path*, or ``None`` when there is none."""
    return dir_view(path.parent).pages.meta(path.name)


def _rewrite_page(
    meta: dict[str, Any], body: str, old_name: str, new_name: str, *, drop: bool = False
) -> tuple[list[str], str]:
    """``(aliases to add, rewritten page text)`` for renaming a page from *old_name*.

    With *drop* the old name does not become an alias, and leaves the aliases and headings.
    """
    from athenaeum.merge_resolution import add_aliases_to_frontmatter

    new_meta = dict(meta)
    new_meta["name"] = new_name
    aliases_to_add = [old_name] if old_name and not drop else []
    if drop and old_name:
        kept = [a for a in aliases_of(new_meta) if old_name.casefold() not in a.casefold()]
        if kept or "aliases" in new_meta:
            new_meta["aliases"] = kept
        heading = re.compile(rf"^(#+[ \t].*?){re.escape(old_name)}", re.MULTILINE | re.IGNORECASE)
        body = heading.sub(lambda m: f"{m[1]}{new_name}", body)
    new_meta = add_aliases_to_frontmatter(new_meta, aliases_to_add)
    return aliases_to_add, render_frontmatter(new_meta) + body


def _replan(preview: RenamePreview, path: Path) -> tuple[str, str | None] | None:
    """Re-plan the rename against a fresh read of *path*: ``(text, version)``.

    ``None`` when the page is gone. The version is taken before the bytes. A page that
    already carries the new name is written as it is (another writer made the rename).
    """
    page_meta = _page_meta(path)
    raw = read_file(path)
    if raw is None or page_meta is None:
        return None
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    meta, body = parse_frontmatter(text)
    if not isinstance(meta, dict) or not meta:
        raise ConflictError(f"{path.name} lost its frontmatter while it was being renamed")
    old_name = str(meta.get("name", "") or "").strip()
    if old_name == preview.new_name:
        return text, page_meta.version
    preview.aliases_to_add, fresh = _rewrite_page(
        meta, body, old_name, preview.new_name, drop=preview._drop
    )
    preview.old_name = old_name
    return fresh, page_meta.version


def _write_renamed_page(preview: RenamePreview, new_page_path: Path) -> None:
    """Land the renamed page, then remove the old path when the rename moved it.

    The write is conditional on the version the plan was read from; when another writer
    changed the page, the rename is re-planned against what is there now, at most
    :data:`_RENAME_ATTEMPTS` times, then :class:`ConflictError`. A hand-built preview has
    no base version and writes unconditionally, as before.
    """
    old = dir_view(preview.page_path.parent).pages
    new = dir_view(new_page_path.parent).pages
    moved = new_page_path != preview.page_path
    text = preview.rewritten_text
    base = preview._source_version
    created: str | None = None  # version of the page this call created at the new path
    for _attempt in range(_RENAME_ATTEMPTS):
        try:
            if not moved:
                old.put(
                    preview.page_path.name,
                    text.encode("utf-8"),
                    expect=ANY if base is None else base,
                )
                return
            if created is None:
                created = new.put(
                    new_page_path.name,
                    text.encode("utf-8"),
                    expect=ANY if base is None else None,
                )
            else:
                created = new.put(new_page_path.name, text.encode("utf-8"), expect=created)
            old.delete(preview.page_path.name, expect=ANY if base is None else base)
            return
        except ConflictError:
            if moved and created is None:
                # The create-only write refused: the target appeared since the preview.
                raise
            fresh = _replan(preview, preview.page_path)
            if fresh is None:
                if moved:
                    return  # the old path is already gone: nothing is left to remove
                raise
            text, base = fresh
    if moved and created is not None:
        # The rename is abandoned: the page it created at the new path must not stay as a
        # second page with the same uid beside the untouched old one.
        with contextlib.suppress(ConflictError):
            new.delete(new_page_path.name, expect=created)
    raise ConflictError(f"{preview.page_path} kept changing under the rename")


def apply_rename(
    store: StorageFacade,
    preview: RenamePreview,
    *,
    by: str,
    reason: str = "",
    provenance_path: Path | None = None,
) -> RenameApplyResult:
    """Write *preview*'s plan: frontmatter, optional reslug + wikilink rewrite, provenance.

    Raises :class:`~athenaeum.storage.ConflictError` when the page keeps changing under
    the write (five re-plans against a fresh read) or the ``--reslug`` target appeared
    since the preview, before anything was written over it.

    Raises ``ValueError`` if *preview* carries an error or is a no-op —
    callers must check :attr:`RenamePreview.error` / :attr:`RenamePreview.noop`
    first (mirrors :func:`athenaeum.storage_migrate.apply_name_email_rename`'s
    "callers must check confidence first" contract).

    Order mirrors the fold write path's crash-safety discipline: the page
    content lands first (at its final path), the old path is removed only
    if reslugging actually moved it, and inbound-wikilink rewriting (when
    reslugging) happens last, after the renamed page itself is stable and
    can be used as the rewrite's ``skip`` target.
    """
    wiki_root = store.directory("wiki")
    if preview.error is not None:
        raise ValueError(f"cannot apply a rename preview with an error: {preview.error}")
    if preview.noop:
        raise ValueError("cannot apply a no-op rename preview (name unchanged)")

    new_page_path = preview.new_page_path or preview.page_path
    # Issue athenaeum#2621: refuse before any write when the page is on a read-only surface.
    require_writable_paths(
        [new_page_path, preview.page_path], wiki_root.parent, op="entity rename"
    )
    # The same page under another file name shows nothing new.
    with shown_openly(
        (preview.page_path.name, read_file(preview.page_path) or b""), same_page=True
    ):
        _write_renamed_page(preview, new_page_path)
    if new_page_path != preview.page_path:
        from athenaeum.registry import prune_body_email_index

        # the old file name is gone (athenaeum#4241)
        prune_body_email_index(wiki_root, [preview.page_path.name])

    links_rewritten = 0
    link_details: list[dict[str, str]] = []
    if preview.reslug and preview.new_slug != preview.old_slug:
        from athenaeum.merge_resolution import rewrite_inbound_wikilinks

        links_rewritten = rewrite_inbound_wikilinks(
            store,
            [preview.old_slug],
            preview.new_slug,
            skip=new_page_path,
            link_details=link_details,
        )

    shown_slug = preview.old_slug
    if preview._old_cut:  # the log is synced with the wiki
        shown_slug = slugify(preview._old_shown)
        link_details = [{**link, "from_slug": shown_slug} for link in link_details]
    provenance_written = record_rename_provenance(
        store,
        uid=preview.uid,
        old_name=preview._old_shown if preview._old_cut else preview.old_name,
        new_name=preview.new_name,
        by=by,
        reason=reason,
        old_slug=shown_slug if preview.reslug else None,
        new_slug=preview.new_slug if preview.reslug else None,
        links_rewritten=link_details or None,
        provenance_path=provenance_path,
    )

    return RenameApplyResult(
        uid=preview.uid,
        old_name=preview.old_name,
        new_name=preview.new_name,
        page_path=new_page_path,
        aliases_added=list(preview.aliases_to_add),
        reslugged=preview.reslug and preview.new_slug != preview.old_slug,
        links_rewritten=links_rewritten,
        link_details=link_details,
        provenance_written=provenance_written,
    )


def pages_linking_to(store: StorageFacade, preview: RenamePreview) -> list[str]:
    """The names of the pages with a ``[[link]]`` or a markdown link to the page that still
    says the old name of *preview*."""
    old = {slugify(preview.old_name), preview.old_slug} - {""}
    found = []
    pages = dir_view(preview.page_path.parent).pages
    for listed in pages.list():
        name = listed.key.name
        text = (pages.read(name) or b"").decode("utf-8", errors="replace")
        links = [
            part
            for link in re.findall(r"\[\[([^\[\]]+)", text)
            for part in link.split("|")
        ] + re.findall(r"\]\(([^()\s#]+)\.md(?=[)#\s])", text)
        # The wiki index is rebuilt by the command; a link left in it is not a page's.
        if name != "_index.md" and any(slug in slugify(part) for part in links for slug in old):
            found.append(name)
    return sorted(found)


def record_rename_provenance(
    store: StorageFacade,
    *,
    uid: str,
    old_name: str,
    new_name: str,
    by: str,
    reason: str = "",
    old_slug: str | None = None,
    new_slug: str | None = None,
    links_rewritten: list[dict[str, str]] | None = None,
    provenance_path: Path | None = None,
    ts: datetime | None = None,
) -> bool:
    """Append one rename-provenance record (who, when, reason, old -> new). Best-effort.

    Mirrors :func:`athenaeum.merge_provenance.record_merge_provenance`'s
    discipline exactly: never raises on an I/O failure — a provenance write must not block a
    rename whose file-level side effects have already happened by the time
    this runs. Failures are logged and swallowed; a storage refusal propagates. Returns
    ``True`` when a record was written.
    """
    try:
        record: dict[str, Any] = {
            "uid": uid,
            "old_name": old_name,
            "new_name": new_name,
            "by": by,
            "reason": reason,
            "at": now_iso(ts),
        }
        if old_slug is not None:
            record["old_slug"] = old_slug
        if new_slug is not None:
            record["new_slug"] = new_slug
        if links_rewritten:
            record["links_rewritten"] = links_rewritten
        target = (
            provenance_path
            if provenance_path is not None
            else default_rename_provenance_path(store)
        )
        line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
        append_file(target, line, whole_lines=True)
        return True
    except (local.LocalRefusal, AccessDenied, BackendKeyError):
        # A storage refusal is a decision, not an I/O failure: it is never swallowed.
        raise
    except Exception as exc:  # noqa: BLE001 — ledger write must never break a rename
        log.debug("rename provenance ledger write skipped (%s): %s", type(exc).__name__, exc)
        return False


def read_rename_provenance(
    store: StorageFacade, *, provenance_path: Path | None = None
) -> list[dict[str, Any]]:
    """Read every rename-provenance record, oldest first. ``[]`` if none exist."""
    target = (
        provenance_path
        if provenance_path is not None
        else default_rename_provenance_path(store)
    )
    raw = read_file(target)
    if raw is None:
        return []
    records: list[dict[str, Any]] = []
    for line in raw.decode("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records
