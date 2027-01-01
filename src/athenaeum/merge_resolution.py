# SPDX-License-Identifier: Apache-2.0
"""Carry out the ruling on a queued merge proposal (athenaeum#3334).

:mod:`athenaeum.pending_merges` holds the record of a proposal: how a block of
``wiki/_pending_merges.md`` is written, parsed, revalidated and archived. This
module does what an approve or a reject says. :func:`resolve_merge` is its entry
point. An approve writes a new merged page or folds the sources into an existing
one: it widens the canonical page's coordinates, rewrites inbound links and
turns the folded pages into tombstones. A reject records a declaration on a
source page so the pair is not proposed again. Either way the block in the queue
is marked resolved.

Layering: routines (tier 6). It uses :mod:`athenaeum.comparator`,
:mod:`athenaeum.decision_framing`, :mod:`athenaeum.contact_record_fold` and the
vector index in :mod:`athenaeum.search`, which the record module may not import.
``pending_merges`` calls nothing here.
"""

from __future__ import annotations

import contextlib
import fnmatch
import functools
import hashlib
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Literal, ParamSpec

from athenaeum import storage
from athenaeum.answers import (
    answer_body,
    engine_text,
    parse_pending_questions,
    resolve_by_id,
)
from athenaeum.clock import now_iso

# Issue athenaeum#716 (lane 716-B): reuse the ALREADY-EXISTING coordinate
# widening primitive rather than writing a second one (comparator.py's own
# docstring, athenaeum#715 AC9).
from athenaeum.comparator import CoordinateWidenImpossible, widen_dimension
from athenaeum.content_hashing import content_hash
from athenaeum.decision_framing import (
    WIDEN_CANDIDATES_LABEL,
    match_widen_candidate,
)
from athenaeum.declared_relationships import (
    DeclaredRelationshipFacts,
    merge_rejection_conflict,
)
from athenaeum.dimensions import (
    DEFAULT_REGISTRY,
    UNIVERSAL_MARKER,
    Dimension,
    DimensionKind,
    DimensionRegistry,
    NullMeans,
    coordinate_value,
    parsed_coordinate,
)
from athenaeum.fold_bodies import (
    FoldBodyUndoError,
)
from athenaeum.fold_bodies import (
    stash_page as _stash_fold_source,
)
from athenaeum.fold_bodies import (
    stub_meta as _fold_stub_meta,
)
from athenaeum.merge_provenance import WRITE_KIND_CONTACTS, record_merge_provenance
from athenaeum.models import (
    BUCKET_DURABILITY,
    UnreadableFrontmatterError,
    alias_key,
    aliases_of,
    has_stacked_frontmatter,
    has_unreadable_frontmatter,
    is_tombstone,
    parse_bucket,
    parse_frontmatter,
    parse_valid_until,
    render_frontmatter,
    resolve_page_type,
    slugify,
    stamp_tombstone,
    tombstone_target,
)
from athenaeum.page_names import public_name
from athenaeum.page_relations import RelationError, set_relation
from athenaeum.pending_merges import (
    CHECKBOX_RE,
    NAME_COLLISION_RATIONALE_PREFIX,
    READ_ERRORS,
    PendingMerge,
    archive_stale_merge_block,
    cas_rewrite,
    file_door,
    file_present,
    find_identity_pages,
    is_file,
    list_files,
    parse_merge_block,
    read_file_bytes,
    read_file_text,
    read_text_versioned,
    resolve_source_path,
    resolve_target_page,
    resolved_path,
    split_merge_blocks,
    widen_questions_for,
    withdraw_widen_questions_for_proposals,
    write_or_replan,
    write_text,
)
from athenaeum.privacy_decide import UndecidedText
from athenaeum.queue_privacy import raise_question
from athenaeum.sidecar_blocks import (
    escape_block_text,
)
from athenaeum.storage import (
    ANY,
    ConflictError,
    HistoryError,
    local,
    refuse_read_only_write,
)
from athenaeum.store_boundary import (
    CrossStoreMergeError,
    assert_same_surface,
    locator_for,
)
from athenaeum.stricter_note import keep_pointers, label_as, label_rule, labels_differ
from athenaeum.undone_folds import (
    ERROR_UNDONE_BEFORE,
    UNDONE_BEFORE_MESSAGE,
    undone_between_pages,
)

log = logging.getLogger(__name__)


# Same overall grammar as :data:`athenaeum.resolutions._WIKILINK_RE`
# (Obsidian-style ``[[slug]]`` / ``[[slug|alias]]``) but with the optional
# ``|alias`` suffix captured as its own group (group 2, including the
# leading ``|``) so a rewrite can repoint the target (group 1) while
# preserving the rendered alias text verbatim. Kept as a SEPARATE pattern
# object rather than adding a capturing group to the shared one — that
# regex is a public module attribute other code may already rely on
# matching group(1) as "the whole match's only group".
_WIKILINK_REWRITE_RE = re.compile(r"\[\[([^\[\]|\n]+?)(\|[^\[\]\n]*)?\]\]")


def _withdraw_stale_widen_question(
    pending_path: Path,
    target_slug: str,
    dimension_name: str,
    resolved_value: Any,
    proposal_id: str,
) -> None:
    """Resolve (not re-raise) an EARLIER ``fold_widen_impossible`` pending
    question this exact fold previously raised against *dimension_name* —
    issue athenaeum#2071: once the fold settles that dimension on its own,
    the question athenaeum#2069 raised asking a human "what should the
    canonical's value be?" is now stale (the answer already landed on
    disk). Reuses :func:`athenaeum.answers.resolve_by_id`
    — the SAME flip-checkbox-and-archive-on-next-tick path a human
    answering by hand goes through — rather than inventing a second
    "withdraw" mechanism; a block this resolves gets archived on the next
    ``ingest-answers`` run exactly like any other answered question.

    Issue athenaeum#2514 AC4: called PER DIMENSION, from inside the widen
    loop, the moment that dimension stops needing a human — not once at
    the end of a fold that succeeded. A fold refused on dimension B left
    dimension A's already-moot question open forever, because the only
    withdrawal ran after every refusal point; 12 such questions, made
    stale by athenaeum#2083 on 2026-10-22, were still open three weeks
    later. Whether the FOLD applies is a different question from whether
    THIS dimension still needs an answer, and only the second one decides
    this.

    Matches by ``entity == target_slug`` and the dimension name embedded in
    the question text (the exact phrasing the pending-decision branch below
    raises) rather than by id, since this fold has no record of which id a
    PRIOR run (athenaeum#2069, pre-fix) minted for it.

    Issue athenaeum#2117: ``entity + dimension`` alone is proposal-blind —
    when two proposals both fold into the same canonical and each raised an
    open ``subject`` widen question, resolving one withdrew the other's too,
    even though the other proposal's fold was never decided. *proposal_id*
    (the resolving fold's :attr:`PendingMerge.id`) narrows the match: a
    question whose description names a DIFFERENT ``(proposal <id>)`` is left
    alone. A question with no ``(proposal ...)`` marker at all — raised
    before athenaeum#2115 added that marker to the description — has no
    proposal to compare against, so it is still withdrawn by entity +
    dimension alone; otherwise a legacy queue item would strand forever
    with nothing left to resolve it.

    Best-effort and silent on any failure (file missing, no matching
    question, a human already answered it in the meantime, ...) — this is
    cleanup of a now-stale question, never a precondition for the fold
    itself, which has already succeeded by the time this is called.
    """
    if not file_present(pending_path):
        return
    try:
        questions = parse_pending_questions(pending_path)
    except (OSError, UnicodeDecodeError, ValueError):
        return
    marker = f"its {dimension_name!r} coordinate"
    proposal_marker = f"(proposal {proposal_id})"
    for pq in questions:
        if pq.answered or pq.entity != target_slug or marker not in pq.question:
            continue
        if "(proposal " in pq.description and proposal_marker not in engine_text(pq):
            # Names a DIFFERENT proposal's fold, or is no text of the engine -- not this
            # one's to resolve.
            continue
        resolve_by_id(
            pending_path,
            pq.id,
            (
                f"Resolved automatically (athenaeum#2071, athenaeum#2514): "
                f"the fold of proposal {proposal_id} settles the canonical's "
                f"{dimension_name!r} coordinate as {resolved_value!r} without "
                "a human — this question no longer needs an answer, whether "
                "or not the fold itself goes on to apply."
            ),
        )


def _fold_target_is_noncanonical_source(
    merge_target_name: str,
    sources: Sequence[str],
    resolved_target: Path,
    store: storage.StorageFacade,
    root: Path,
    location: str | None = None,
) -> bool:
    """Whether an approve would fold INTO a source other than the canonical page
    (issue athenaeum#4043, the approve-time second line of defence).

    The canonical page is ``sources[0]``, the order ``propose-fold`` and the
    fold-question path write. Refuses only when *resolved_target* is a later
    source AND at least two sources own the target slug: the target was picked
    from an ambiguous set by sort order, not by the proposal. A proposal where
    only one source owns the slug (an attribution fold lists its owner page
    second) is unaffected, and so is one whose ``merge_target_name`` is the
    target's exact filename stem (the auto-apply, name-collision and
    qualified-name writers name the canonical page that way, in any source
    position).
    """
    if len(sources) < 2 or merge_target_name == resolved_target.stem:
        return False

    def _abs(s: str) -> Path:
        p = Path(s)
        return resolved_path(p if p.is_absolute() else root / p)

    source_resolved = [_abs(s) for s in sources]
    target = resolved_path(resolved_target)
    if target == source_resolved[0] or target not in source_resolved[1:]:
        return False
    owners = {
        resolved_path(p) for p in find_identity_pages(merge_target_name, store, location=location)
    }
    return sum(1 for s in set(source_resolved) if s in owners) >= 2


def _rewrite_block_resolved(
    block_text: str,
    decision: Literal["approve", "reject", "attach-as-subpage"],
    note: str,
    *,
    auto_applied: bool = False,
    answered_at: str | None = None,
) -> str:
    """Flip the checkbox and tag the block with decision + note.

    ``auto_applied`` (issue athenaeum#602): when ``True``, an additional
    ``**Auto-applied**: true`` line is written — the human-readable marker
    that this ``approve`` was finalized by the T2 reasoning tier's
    auto-finalize path, not by a human reviewing the block. Never written
    on a ``reject`` (auto-finalize never rejects) or on an ordinary
    human approve (the default, ``False``, adds nothing — a pre-athenaeum#602
    resolved block and an ordinary human approve are byte-identical to
    before this existed).

    ``answered_at`` (issue athenaeum#1990): the decision-time metric's
    resolution-side timestamp, written as a ``**Answered at**:`` line.
    Defaults to the current instant (:func:`athenaeum.clock.now_iso`).
    """
    stamp = answered_at or now_iso()
    lines = block_text.splitlines()
    new_lines: list[str] = []
    flipped = False
    for line in lines:
        if not flipped:
            m = CHECKBOX_RE.match(line)
            if m:
                new_lines.append(f"- [x] {m.group('question').strip()}")
                flipped = True
                continue
        new_lines.append(line)
    new_lines.append("")
    new_lines.append(f"**Decision**: {decision}")
    if note:
        new_lines.append(f"**Note**: {escape_block_text(note)}")
    if auto_applied:
        new_lines.append("**Auto-applied**: true")
    new_lines.append(f"**Answered at**: {stamp}")
    return "\n".join(new_lines).rstrip() + "\n"


def _read_only_preflight(
    paths: Iterable[Path | str],
    root: Path,
    *,
    op: str,
    store: storage.StorageFacade,
    location: str | None = None,
) -> dict | None:
    """A ``{"ok": False, "error_code": "read_only_surface", ...}`` refusal when any
    of *paths* lies on a read-only surface (athenaeum#2621), else ``None``.

    Run BEFORE any mutation: a merge or fold that would rewrite, tombstone or
    re-link a page on a read-only mount is refused whole, never half-applied.

    *store* and *location* (athenaeum#3919) are what stored sources are looked up
    through: the store of the wiki directory *root*.
    """
    for item in paths:
        # A string is a stored ``**Sources**`` entry: resolve it the way the
        # merge itself does, so a page on an extra surface is found too.
        path = (
            (resolve_source_path(item, store=store, location=location) or Path(item))
            if isinstance(item, str)
            else item
        )
        refusal = refuse_read_only_write(path, root.parent, op=op)
        if refusal is not None:
            return {
                "ok": False,
                "error_code": "read_only_surface",
                "message": refusal,
                "resolved_block": None,
            }
    return None


def _add_merge_rejection_declaration(
    source_path: Path, other_name: str, root: Path | None = None
) -> bool:
    """Append ``other_name`` to ``merge_rejected_with:`` in ``source_path``'s frontmatter.

    Issue athenaeum#715. Used by ``resolve_merge(reject)`` to record an
    HONEST, non-directional suppression marker — a human reviewed this
    pair and decided they are NOT the same claim. This is the direct
    replacement for a former ``_add_refines_declaration`` helper that
    wrote this same suppression fact into ``refines:`` (a fabricated
    directional "A refines B" claim that was never adjudicated);
    :func:`athenaeum.declared_relationships.declared_relationship` reads
    this field and returns the distinct ``"declared-merge-rejection"``
    rationale, so Lane 1's
    declared-pair short-circuit still suppresses future detector firings
    on this pair — with NO config gate — while never again writing
    ``refines:`` to record a rejection. Mechanically identical to the
    prior helper (atomic write, idempotent/order-preserving append, same
    error handling) — only the frontmatter key and the value's meaning
    changed. Returns True when the file was modified.

    Migration note: existing corpus pages may already carry fabricated
    ``refines:`` edges written by rejections recorded before this change.
    This function stops writing NEW ones; it does not rewrite any
    existing store — that is a separate, not-yet-scheduled migration.
    """
    # Issue athenaeum#2621: never stamp a page on a read-only mount.
    _ro = refuse_read_only_write(
        source_path,
        (root or source_path.parent).parent,
        op="merge rejection stamp",
    )
    if _ro is not None:
        log.warning("pending_merges: %s", _ro)
        return False
    if not is_file(source_path):
        log.warning("pending_merges: source file missing: %s", source_path)
        return False
    try:
        text, version = read_text_versioned(source_path)
    except READ_ERRORS:
        return False
    if text is None:
        return False
    target_slug = slugify(other_name)

    def declare(current: str) -> str | None:
        if has_unreadable_frontmatter(current):
            log.warning("pending_merges: unreadable frontmatter, not stamping %s", source_path)
            return None
        meta, body = parse_frontmatter(current)
        if not isinstance(meta, dict):
            meta = {}
        rejected_raw = meta.get("merge_rejected_with")
        if isinstance(rejected_raw, list):
            existing = [str(r) for r in rejected_raw]
        elif isinstance(rejected_raw, str) and rejected_raw.strip():
            existing = [rejected_raw.strip()]
        else:
            existing = []
        if any(slugify(r) == target_slug for r in existing):
            return None
        existing.append(other_name)
        meta["merge_rejected_with"] = existing
        return render_frontmatter(meta) + body

    new_text = declare(text)
    if new_text is None:
        return False
    return write_or_replan(source_path, new_text, version, declare)


def _source_slugs(sources: list[str]) -> list[str]:
    """Derive the wiki slug each source path would use, deduped, order-preserved.

    Sources on a ``fold-into-existing`` proposal are wiki-tree pages being
    folded away (see :func:`athenaeum.merge._classify_merge_write_kind` —
    the pre-existing-target check that produced this write_kind implies the
    cluster's members are themselves wiki entries, not raw intake). The
    slug is derived from the filename stem exactly like
    :func:`athenaeum.resolutions._build_sibling_index`'s fallback, so it
    matches how the same file would be looked up as a wikilink target.
    """
    out: list[str] = []
    seen: set[str] = set()
    for src in sources:
        stem = Path(src).stem
        slug = slugify(stem)
        if slug and slug not in seen:
            seen.add(slug)
            out.append(slug)
    return out


def rewrite_inbound_wikilinks(
    store: storage.StorageFacade,
    old_slugs: list[str],
    canonical_slug: str,
    *,
    location: str | None = None,
    skip: Path | None = None,
    touched: list[Path] | None = None,
    link_details: list[dict[str, str]] | None = None,
    redact: bool = False,
) -> int:
    """Rewrite every ``[[old-slug]]`` / ``[[old-slug|text]]`` link to canonical.

    With *redact* (an old slug that is itself contact data, the email rename) each rewrite
    keeps no undo copy of the old link text (athenaeum#3790).

    Walks every ``*.md`` directly under ``wiki_root`` (sidecars like
    ``_pending_merges.md`` are skipped — filenames starting with ``_`` are
    never link targets) and repoints any wikilink whose slugified target
    matches one of ``old_slugs`` at ``canonical_slug``. The rendered
    ``|alias-text`` portion (if present) is preserved verbatim — only the
    link TARGET changes, not the displayed text. ``skip`` excludes the
    canonical page itself (it may legitimately reference its own former
    slug in body prose describing the merge).

    ``touched``, when supplied, has every actually-modified path appended
    to it (issue athenaeum#947 — ``resolve_merge``'s fold commit needs the
    exact set of sibling pages this call rewrote so it can scope its
    ``git add`` pathspec to them; the return value here is only a count).
    Additive optional parameter — :mod:`athenaeum.storage_migrate`'s
    existing call site, which only wants the count, is unaffected.

    ``link_details``, when supplied, has one ``{"path", "from_slug",
    "to_slug"}`` dict appended per (file, old-slug) pair actually rewritten
    in that file — ``path`` relative to ``wiki_root`` (issue athenaeum#716,
    lane 716-B: the merge-provenance ledger's ``links_rewritten`` needs the
    per-link detail, not just a count, to be "sufficient to reverse the
    operation"). One entry per distinct old slug rewritten in a file, not
    one per occurrence — a file with three ``[[old-a]]`` links and one
    ``[[old-b]]`` link, both folded into ``canonical``, gets exactly two
    entries. Additive optional parameter — the existing count-only callers
    (:mod:`athenaeum.storage_migrate`, and this module's own call site when
    it only needs the int) are unaffected by leaving this ``None``.

    Returns the number of files modified. Best-effort: unreadable files are
    skipped, not fatal.
    """
    wiki_root = store.directory("wiki", location=location)
    if not old_slugs:
        return 0
    old_slug_set = set(old_slugs)
    n = 0
    try:
        skip_resolved = resolved_path(skip) if skip is not None else None
    except OSError:
        skip_resolved = skip
    for path in [
        p
        for p in list_files(storage.dir_view(wiki_root), recursive=False)
        if fnmatch.fnmatchcase(p.name, "*.md")
    ]:
        if path.name.startswith("_"):
            continue
        if skip is not None:
            try:
                if resolved_path(path) == skip_resolved:
                    continue
            except OSError:
                if path == skip:
                    continue
        matched_old_slugs: set[str] = set()

        def _replace(m: "re.Match[str]") -> str:
            target = m.group(1).strip()
            ts = slugify(target)
            if ts not in old_slug_set:
                return m.group(0)
            matched_old_slugs.add(ts)
            alias_suffix = m.group(2) or ""
            return f"[[{canonical_slug}{alias_suffix}]]"

        def _rewrite(current: str | None) -> str | None:
            # Re-run on every re-read, so a page another writer changed meanwhile
            # is rewritten from its new text and the detail below matches it.
            matched_old_slugs.clear()
            if current is None:
                return None
            new_text = _WIKILINK_REWRITE_RE.sub(_replace, current)
            return None if new_text == current else new_text

        if cas_rewrite(path, _rewrite, skip_unreadable=True, redact=redact) is not None:
            n += 1
            if touched is not None:
                touched.append(path)
            if link_details is not None:
                try:
                    rel_path = str(path.relative_to(wiki_root))
                except ValueError:
                    rel_path = path.name
                for old_slug in sorted(matched_old_slugs):
                    link_details.append(
                        {
                            "path": rel_path,
                            "from_slug": old_slug,
                            "to_slug": canonical_slug,
                        }
                    )
    return n


def add_aliases_to_frontmatter(meta: dict, new_aliases: list[str]) -> dict:
    """Return ``meta`` with ``new_aliases`` unioned into ``aliases:``, deduped.

    Existing ``aliases:`` entries are preserved in order; new ones are
    appended, skipping any already present (by slug equivalence, so
    ``"Old Topic"`` and ``"old-topic"`` are not both recorded). Non-list
    (or absent) existing ``aliases:`` is treated as empty rather than
    raising — a malformed sidecar field should not block the fold.
    """
    existing = aliases_of(meta)
    existing_slugs = {alias_key(a) for a in existing}
    merged = list(existing)
    for alias in new_aliases:
        if alias_key(alias) not in existing_slugs:
            existing_slugs.add(alias_key(alias))
            merged.append(alias)
    out = dict(meta)
    if merged:
        out["aliases"] = merged
    return out


def add_merge_rejected_with_to_frontmatter(meta: dict, new_entries: list[str]) -> dict:
    """Return ``meta`` with ``new_entries`` unioned into ``merge_rejected_with:``.

    Issue athenaeum#2546 ("carried through folds"): the sibling of
    :func:`add_aliases_to_frontmatter` for the OTHER field a fold must
    carry forward — a never-merge link is adjudicated per claim, not per
    file, so it must survive the file that held it folding away. Same
    dedup-by-slug, order-preserving append; non-list/absent existing value
    is treated as empty.
    """
    existing_raw = meta.get("merge_rejected_with")
    existing = [str(r) for r in existing_raw] if isinstance(existing_raw, list) else []
    existing_slugs = {slugify(r) for r in existing}
    merged = list(existing)
    for entry in new_entries:
        if slugify(entry) not in existing_slugs:
            existing_slugs.add(slugify(entry))
            merged.append(entry)
    out = dict(meta)
    if merged:
        out["merge_rejected_with"] = merged
    return out


def _purge_vector_ids(
    slugs: list[str],
    *,
    cache_dir: Path | None,
    search_backend: str | None,
    embedding_model: str | None,
) -> int:
    """Best-effort vector-store purge for deleted wiki slugs (issue athenaeum#425).

    A no-op (returns 0) when ``cache_dir`` is not supplied, the configured
    backend is not ``"vector"``, or chromadb is unavailable — vector purge
    is opportunistic hygiene, never a hard dependency of ``resolve_merge``.
    Filenames are the vector store's id space (see
    :meth:`athenaeum.search.VectorBackend._add_records`), so a slug's id is
    ``"<slug>.md"``.
    """
    if not slugs or cache_dir is None:
        return 0
    if search_backend is not None and search_backend != "vector":
        return 0
    try:
        from athenaeum.search import VectorBackend
    except ImportError:
        return 0
    ids = [f"{slug}.md" for slug in slugs]
    try:
        return VectorBackend(embedding_model=embedding_model).purge_ids(ids, cache_dir)
    except Exception:  # noqa: BLE001 — purge must never break the merge
        log.debug("pending_merges: vector purge skipped for ids=%s", ids)
        return 0


def same_file(a: Path, b: Path) -> bool:
    """True when ``a`` and ``b`` denote the same file (issue athenaeum#748).

    Compares the files' identity (inode with size and times, which a hardlink
    shares; the probe does not carry the device) when both paths exist (catches
    hardlinks and distinct spellings of one file), and falls back to comparing the
    resolved paths otherwise so the check is meaningful even when one side has
    already been removed. Never raises — a comparison error degrades to ``False``
    (treat as distinct) so this guard can only ever PREVENT a delete, never cause
    one.
    """
    try:
        found_a, found_b = local.probe(a), local.probe(b)
        if found_a.exists and found_b.exists:
            return found_a.resolved == found_b.resolved or (
                found_a.ino == found_b.ino
                and found_a.size == found_b.size
                and found_a.mtime_ns == found_b.mtime_ns
                and found_a.ctime_ns == found_b.ctime_ns
            )
        return found_a.resolved == found_b.resolved
    except OSError:
        return False


def _commit_scoped(repo: "storage.Repository", rel_paths: list[str], message: str) -> None:
    """Commit exactly *rel_paths* (repository-relative) if any changed (issue athenaeum#947).

    Scoped to the named paths, never the whole tree, so an operator's OTHER
    pre-staged or modified content can never be swept into the commit. A path
    with no change commits nothing. A git failure degrades to a logged warning
    rather than raising out of a fold: a fold must never crash on a git hiccup;
    it may only ever fail closed via an explicit ``error_code``. A refusal by the
    store (an authorization or read-only-surface refusal) is not a git failure and
    propagates.
    """
    try:
        if repo.uncommitted(rel_paths):
            repo.commit_paths(rel_paths, message)
    except HistoryError as exc:
        log.warning("pending_merges: git commit skipped (%s): %s", message, exc)


def _find_git_repo(
    store: storage.StorageFacade, *, location: str | None = None
) -> Path | None:
    """Resolve the git repository containing *wiki_root* (issue athenaeum#947).

    ``_apply_fold_into_existing`` / ``resolve_merge`` are only ever handed
    ``wiki_root`` (conventionally ``<knowledge_root>/wiki``) — never the
    containing ``knowledge_root`` itself. Other modules that gate destructive
    writes on git (:func:`athenaeum.decay_sweep.apply_sweep`,
    :func:`athenaeum.corrections.retire_batch`) are handed ``knowledge_root``
    directly and can just check for a repository at it; that idiom is not
    available here without threading a brand-new parameter through every
    ``resolve_merge`` caller (the MCP tool, the CLI, every test). Instead, ask
    the storage package for the repository that contains *wiki_root*
    (``git rev-parse --show-toplevel``), which finds the repository root
    regardless of how many directories separate ``wiki_root`` from it, and
    works identically whether ``wiki_root`` IS the repository root or a
    subdirectory of it.

    Never raises. Any failure — git not installed, ``wiki_root`` missing,
    not inside a work tree, or anything else — degrades to ``None``, which
    the caller (``resolve_merge``) treats as "no git repo" and refuses the
    fold. This function must fail SAFE (refuse), never fail OPEN (proceed
    without git).
    """
    wiki_path = store.directory("wiki", location=location)
    try:
        return storage.repository_root(wiki_path)
    except (OSError, ValueError, HistoryError):
        return None


# ---------------------------------------------------------------------------
# Coordinate widening / narrowing-invariant (issue athenaeum#716, lane 716-B)
# ---------------------------------------------------------------------------
#
# "Coordinates widen, never narrow": when a fold consolidates several pages'
# separator-dimension coordinates (valid-time, scope, subject, memory-class —
# whichever a deployment's registry declares with ``separates=True``) onto
# one canonical page, the canonical must end up at least as wide as every
# source it absorbed. :func:`_widen_over_metas` computes that widest
# coordinate by folding :func:`athenaeum.comparator.widen_dimension` (the
# EXISTING primitive, athenaeum#715 AC9 — reused here rather than
# reimplemented) across however many metas are involved;
# :func:`write_coordinate` is its write-side mirror, round-tripping a
# widened value back into the frontmatter key(s) :func:`athenaeum.dimensions
# .coordinate_value` reads it from; :func:`_coordinate_is_at_least_as_wide`
# is the narrowing-invariant predicate itself, called from
# :func:`_apply_fold_into_existing` as a hard refusal (never a later repair)
# per the issue's "silent scope collapse is a fold bug by definition".


def write_coordinate(meta: dict[str, Any], dimension: Dimension, value: Any) -> None:
    """Write *value* (the shape :func:`widen_dimension` returns) back into
    *meta* for *dimension*, in place — the inverse of
    :func:`athenaeum.dimensions.coordinate_value` /
    :func:`athenaeum.dimensions.parsed_coordinate`.

    ``valid-time`` is the one kernel dimension split across TWO frontmatter
    keys (``valid_from``/``valid_until``) with an on-disk INCLUSIVE
    ``valid_until`` — :func:`parsed_coordinate`'s own docstring documents the
    exclusive-until conversion at the read boundary; this is that
    conversion's mirror at the write boundary. Every other separator
    dimension (kernel or operator-declared) round-trips through a single
    bare value key, so a generic ``meta[key] = value`` suffices. ``value is
    None`` removes the key rather than writing a null — absent and
    explicitly-null are not the same frontmatter shape, and "no coordinate"
    should read as absent, matching how every bare-key dimension already
    reads a missing key as ``None`` (:func:`coordinate_value`).
    """
    if dimension.name == "valid-time":
        from_date, until_exclusive = value if value is not None else (None, None)
        if from_date is not None:
            meta["valid_from"] = from_date.isoformat()
        else:
            meta.pop("valid_from", None)
        if until_exclusive is not None:
            meta["valid_until"] = (until_exclusive - timedelta(days=1)).isoformat()
        else:
            meta.pop("valid_until", None)
        return
    if dimension.name == "scope":
        key = "claimed_scope"
    elif dimension.name == "subject":
        key = "subject"
    elif dimension.name == "memory-class":
        key = "memory_class"
    else:
        key = dimension.name
    if value is None:
        meta.pop(key, None)
    else:
        meta[key] = value


def _keep_longest_lived_expiry(meta: dict[str, Any], pages: list[dict[str, Any]]) -> None:
    """Give the merged page *meta* the longest life any of *pages* has (athenaeum#4541).

    A page with no ``valid_until`` has no end, so then neither has the merged one. A page
    with no bucket is kept, so a shorter-lived page's bucket is not taken over.
    """
    ends = [parse_valid_until(page) for page in pages]
    if any(end is None for end in ends):
        meta.pop("valid_until", None)
        meta.pop("valid_until_derived", None)
    elif "valid_until" in meta:
        meta["valid_until"] = max(end for end in ends if end).isoformat()
    # The date is the compile's only if each page's own was; else it is an owner's.
    recorded = any("valid_until_derived" in page for page in pages)
    ours = "valid_until" in meta and all(
        page.get("valid_until_derived")
        and parse_valid_until({"valid_until": page["valid_until_derived"]}) == end
        for page, end in zip(pages, ends, strict=True)
    )
    meta.pop("valid_until_derived", None)
    if recorded:
        meta["valid_until_derived"] = meta["valid_until"] if ours else ""
    buckets = [parse_bucket(page) for page in pages]
    if not all(buckets):
        meta.pop("bucket", None)
    elif "bucket" in meta:
        meta["bucket"] = max(buckets, key=lambda b: BUCKET_DURABILITY.get(b, 0))


def _widen_over_metas(dimension: Dimension, metas: list[dict[str, Any]]) -> Any:
    """Fold :func:`widen_dimension` across *metas* in order.

    Returns the single widest coordinate covering all of them, in the same
    shape :func:`widen_dimension` itself returns (an ``(from, until)``
    interval tuple, or a raw string for HIERARCHY/ENUM/IDENTITY). ``metas``
    with fewer than one entry returns ``None``; a single entry returns that
    entry's own coordinate (parsed for INTERVAL, raw otherwise) unchanged.
    """
    if not metas:
        return None
    acc: dict[str, Any] = dict(metas[0])
    value = (
        parsed_coordinate(dimension, acc)
        if dimension.kind == DimensionKind.INTERVAL
        else coordinate_value(dimension, acc)
    )
    for meta in metas[1:]:
        value = widen_dimension(dimension, acc, meta)
        acc = {}
        write_coordinate(acc, dimension, value)
    return value


def _coordinate_is_at_least_as_wide(
    dimension: Dimension, wide_meta: Mapping[str, Any], narrow_meta: Mapping[str, Any]
) -> bool:
    """True when *wide_meta*'s coordinate on *dimension* is AT LEAST AS WIDE
    as *narrow_meta*'s — the narrowing-invariant predicate (issue athenaeum#716:
    "the narrowing invariant is the mirror of widening"). ``False`` is the
    ONLY failure signal this predicate ever returns; a caller refuses the
    fold on ``False`` rather than attempting a repair.

    An absent coordinate on EITHER side never fails the check — mirrors
    :func:`widen_dimension`'s own treatment of a missing side (the other
    side's value is taken as-is, neither widened nor narrowed), and matches
    every kernel separator dimension's ``null_means`` semantics (``scope``/
    ``valid-time`` are ``NullMeans.UNIVERSAL`` — absent means "applies
    everywhere", the WIDEST possible state, never narrower than anything).
    """
    if dimension.kind == DimensionKind.INTERVAL:
        wide = parsed_coordinate(dimension, wide_meta)
        narrow = parsed_coordinate(dimension, narrow_meta)
        if wide is None or narrow is None:
            return True
        wide_from, wide_until = wide
        narrow_from, narrow_until = narrow
        from_ok = wide_from is None or (
            narrow_from is not None and narrow_from >= wide_from
        )
        until_ok = wide_until is None or (
            narrow_until is not None and narrow_until <= wide_until
        )
        return from_ok and until_ok
    raw_wide = coordinate_value(dimension, wide_meta)
    raw_narrow = coordinate_value(dimension, narrow_meta)
    if raw_wide is None or raw_narrow is None:
        return True
    if raw_wide == UNIVERSAL_MARKER:
        # The explicit "applies everywhere" escape already covers any
        # concrete *raw_narrow*, independent of dimension kind -- mirrors
        # widen_dimension's own UNIVERSAL_MARKER short-circuit, so a
        # widen that substituted this value always passes its own
        # narrowing check back.
        return True
    if dimension.kind == DimensionKind.HIERARCHY:
        wide_parts = str(raw_wide).strip().lower().split("/")
        narrow_parts = str(raw_narrow).strip().lower().split("/")
        # "wide" is at least as wide as "narrow" iff wide is a prefix of (or
        # equal to) narrow -- the same ancestor-prefix test
        # widen_dimension's own HIERARCHY branch relies on.
        return wide_parts == narrow_parts[: len(wide_parts)]
    # ENUM / IDENTITY: no graduated width -- "at least as wide" means equal
    # (a real mismatch here means these claims should never have reached a
    # fold together; refusing is the correct, safe outcome).
    return raw_wide == raw_narrow


def _json_safe_coordinate(value: Any) -> Any:
    """Render a widened coordinate value (interval tuples carry ``date``
    objects) into something :func:`json.dumps` accepts, for the
    ``coordinates_widened`` provenance-ledger field."""
    if isinstance(value, tuple):
        return [v.isoformat() if hasattr(v, "isoformat") else v for v in value]
    return value


def _backfill_stub_canonical_coordinates(
    prior_meta: dict[str, Any],
    source_metas_in_order: list[dict[str, Any]],
    *,
    registry: DimensionRegistry,
    human_approved: bool,
) -> dict[str, Any]:
    """Give a STUB canonical the separator coordinates its sources carry,
    in place, and report what was filled (issue athenaeum#2514 AC3).

    A stub is a canonical page with NO frontmatter whatsoever — either none
    at all (the live corpus's five ``## From wiki/...`` pages) or an empty
    ``{}`` block (the sixth). Both parse to an empty mapping, which is the
    whole predicate: this never touches a canonical that carries any
    frontmatter, so a page that deliberately omits ONE coordinate still
    falls through to the pending-question path that exists to ask about it.

    *source_metas_in_order* is consulted in order and the FIRST entry
    carrying a concrete value for a dimension wins — the folded sources
    first (they are the real evidence) and the proposal's own draft last.
    Values round-trip through :func:`athenaeum.dimensions.coordinate_value` /
    :func:`parsed_coordinate` / :func:`write_coordinate`, the same pair the
    widen loop itself uses, so no second frontmatter-key mapping exists to
    drift.

    HUMAN-APPROVED folds only, matching the athenaeum#2115 AC3 rule this
    unblocks: the approval is what rules the pages to be the same thing, and
    without it a backfill would be inventing a coordinate for a page no
    human has looked at.
    """
    if not human_approved or prior_meta:
        return {}
    filled: dict[str, Any] = {}
    for dimension in registry:
        if not dimension.separates:
            continue
        for meta in source_metas_in_order:
            value = (
                parsed_coordinate(dimension, meta)
                if dimension.kind == DimensionKind.INTERVAL
                else coordinate_value(dimension, meta)
            )
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            write_coordinate(prior_meta, dimension, value)
            filled[dimension.name] = value
            break
    return filled


def _answered_widen_value(
    pending_path: Path,
    proposal_id: str,
    dimension_name: str,
    candidates: list[str],
) -> tuple[str, str] | None:
    """The ``(value, answer_id)`` a human gave for proposal *proposal_id*'s
    widen question on *dimension_name*, or ``None`` (issue athenaeum#2115).

    An answered block leaves ``_pending_questions.md`` for
    ``_pending_questions_archive.md`` on the same ``ingest-answers`` tick that
    flips it, so both files are read. Only an answer that names one of
    *candidates* counts: free text is never turned into a coordinate value.
    The newest matching answer wins (the pending file is read last, and
    within each file a later block is a later answer).
    """
    found: tuple[str, str] | None = None
    for path in (
        pending_path.parent / "_pending_questions_archive.md",
        pending_path,
    ):
        for pq in widen_questions_for(path, proposal_id, dimension_name):
            if not pq.answered:
                continue
            first_line = next(
                (ln for ln in answer_body(pq).splitlines() if ln.strip()), ""
            )
            value = match_widen_candidate(first_line, candidates)
            if value is not None:
                found = (value, pq.id)
    return found


def _hold_refusal(
    store: storage.StorageFacade, sources: list[str], target: Path, pm: PendingMerge
) -> dict | None:
    """Pass a hold on *sources* to *target*, or refuse the merge (athenaeum#4361)."""
    from athenaeum.triage_settled import follow_fold

    why = follow_fold(store, [Path(s) for s in sources], target, pm.draft_merged_body)
    if not why:
        return None
    return {
        "ok": False,
        "error_code": "hold_not_recorded",
        "message": f"{why}. Nothing was merged; put that right and answer again",
        "resolved_block": None,
    }


def _with_public_name(
    draft: str,
    before: str,
    *,
    page_id: str,
    store: storage.StorageFacade,
    location: str | None,
) -> tuple[str, bool]:
    """The merged *draft* without a flagged value in its name, and whether one was cut
    (athenaeum#4000): the owner approved a merge, not what is in the name. A page that is there
    keeps the name it had *before*.

    Raises:
        UndecidedText: a privacy detector failed.
    """
    meta, body = parse_frontmatter(draft)
    name = str(meta.get("name") or "").strip() if isinstance(meta, dict) else ""
    if not name or name == before:
        return draft, False
    public = public_name(
        name,
        page_id=str(meta.get("uid") or "").strip() or page_id,
        store=store,
        config=storage.store_config(store),
        page_type=resolve_page_type(meta) or None,
        location=location,
    )
    if not public.count:
        return draft, False
    return render_frontmatter({**meta, "name": before or public.name}) + body, True


def _label_refusal(
    store: storage.StorageFacade, sources: list[str], target: Path
) -> dict | None:
    """Refuse to merge pages whose labels differ (athenaeum#4490). The question stays open."""
    pages = [Path(s) for s in sources]
    if not labels_differ([target, *pages], label_rule(storage.root_config(store))):
        return None
    return {
        "ok": False,
        "error_code": "labels_differ",
        "message": "the pages have different labels (privacy.labels). Nothing was merged",
        "resolved_block": None,
    }


def _with_pointers(sources: list[str], target: Path, pm: PendingMerge) -> PendingMerge:
    """*pm* with every pointer to a kept-off note that its pages have (athenaeum#4490)."""
    have: list[str] = []
    for path in dict.fromkeys([target, *(Path(s) for s in sources)]):
        try:
            have.append(read_file_text(path))
        except READ_ERRORS:
            continue
    draft = keep_pointers("\n".join(have), pm.draft_merged_body)
    return pm if draft == pm.draft_merged_body else replace(pm, draft_merged_body=draft)


def _held_refusal(exc: storage.HeldPublicWrite | UndecidedText | str) -> dict:
    """The merged page has a value nobody cleared, so nothing was merged (athenaeum#4002)."""
    return {
        "ok": False,
        "error_code": "held_for_privacy",
        "message": f"{exc}. Nothing was merged",
        "resolved_block": None,
    }


def _carry_to_merged_page(
    store: storage.StorageFacade,
    sources: list[str],
    target_path: Path,
    pm: PendingMerge,
    *,
    location: str | None,
) -> tuple[list[str], str]:
    """Carry the cleared values of *sources* to the page a merge creates (athenaeum#3999);
    what the clears call those pages and the new one."""
    refs = []
    for source in sources:
        try:
            text = read_file_text(Path(source))
        except READ_ERRORS:
            continue
        meta, _ = parse_frontmatter(text)
        refs.append(storage.clear_page_ref(meta.get("uid"), Path(source).stem))
    draft_meta, _ = parse_frontmatter(pm.draft_merged_body)
    target = storage.clear_page_ref(draft_meta.get("uid"), target_path.stem)
    storage.carry_clears(store, refs, target, location=location)
    return refs, target


def _unreadable_contacts_refusal(
    store: storage.StorageFacade, sources: list[str], target: Path
) -> dict | None:
    """The refusal of a fold of a page whose contact record cannot be read (athenaeum#4556)."""
    from athenaeum.contact_record_fold import refuse_unreadable_contacts

    pages = []
    for source in sources:
        if not same_file(Path(source), target):
            try:
                pages.append(parse_frontmatter(read_file_text(Path(source)))[0] or {})
            except READ_ERRORS:
                continue  # the fold says what is wrong with it
    why = refuse_unreadable_contacts(store, pages)
    if why is None:
        return None
    return {
        "ok": False,
        "error_code": "contact_record_unreadable",
        "message": why,
        "resolved_block": None,
    }


def _private_page_refusal(
    store: storage.StorageFacade, pm: PendingMerge, location: str | None
) -> dict | None:
    """The refusal of a merge whose new page a setting keeps in a private store, or
    whose page is in one already (athenaeum#4486); ``None`` for any other."""
    if location not in (None, storage.DEFAULT_ADAPTER_NAME):
        return None
    meta, _ = parse_frontmatter(pm.draft_merged_body)
    if not isinstance(meta, dict):
        return None
    try:
        place = storage.place_of_new_page(store, storage.store_config(store), meta)
        why = f"the merged page is kept in '{place.location}'" if place and place.private else ""
    except storage.PrivatePagesUnknown as exc:
        return {
            "ok": False,
            "error_code": "private_store_not_readable",
            "message": f"{exc}. Nothing was merged",
            "resolved_block": None,
        }
    except storage.ReadOnlySurfaceError as exc:
        why = str(exc)
    if not why:
        return None
    return {
        "ok": False,
        "error_code": "private_page",
        "message": f"{why}. Nothing was merged; put the merged text there by hand",
        "resolved_block": None,
    }


def _apply_fold_into_existing(
    pm: PendingMerge,
    *,
    target_path: Path,
    target_slug: str,
    store: storage.StorageFacade,
    location: str | None = None,
    repo_root: Path,
    cache_dir: Path | None,
    search_backend: str | None,
    embedding_model: str | None,
    registry: DimensionRegistry = DEFAULT_REGISTRY,
    human_approved: bool = True,
    rejection_cooldown_lapsed: bool = False,
) -> dict:
    """Execute the ``fold-into-existing`` write path (issue athenaeum#425; issue
    athenaeum#716 lane 716-B turned step 5 from a delete into a tombstone and
    added the fold-graph/coordinate preflight below).

    The target IS the canonical existing page. Steps, in order:

    -1. Fold-graph + coordinate preflight (issue athenaeum#716) — refuses
        BEFORE any mutation whatsoever, same shape as the pre-existing
        ``fold_target_missing``/``no_git_repo`` gates in :func:`resolve_merge`:
        the target must not itself already be a tombstone (keeps
        ``folded_into`` acyclic — a live node has no outgoing edge, so
        nothing can ever loop back to it — AND keeps exactly one live
        canonical per fold set), no folded source may already be a
        tombstone (a tombstone's ``folded_into`` is set once, never
        overwritten by a later, different fold), and the canonical's
        post-fold coordinate on every separator dimension must be at least
        as wide as every folded source's (the mirror check for the widening
        this function performs in step 1 — "silent scope collapse is a
        fold bug by definition").
    0. Take a provenance-snapshot commit (Commit A) of the target page and
       every folded-away source, BEFORE any write below touches a byte
       (issue athenaeum#947 — originally so the step-5 DELETE stayed
       recoverable via plain ``git revert``/``git show`` per ``README.md``'s
       recovery guarantee; athenaeum#716 turned step 5 into a tombstone, which
       does not need git to be recoverable at all — the page is never
       removed — but Commit A is KEPT regardless, because it still protects
       the body overwrite (step 1) and the inbound-link rewrite (step 4),
       exactly as it always has). Callers of this function (only
       :func:`resolve_merge`, for ``write_kind == "fold-into-existing"``)
       have already verified ``repo_root`` is a real git repo before
       calling — see the ``no_git_repo`` gate there — so this step is never
       skipped for that write kind.
    1. Write ``draft_merged_body`` (coordinate-widened per the preflight
       above — see :data:`coordinates_widened` in the return value) to
       ``target_path`` (the merged content — same convention as the
       ``create-merged`` path's body write).
    2. Derive the folded-away source slugs (the OTHER sources — a source
       whose own slug already equals the target is the canonical page
       itself reappearing in its own cluster and is not folded away).
    3. Union those slugs into the canonical page's ``aliases:``
       frontmatter, deduped.
    4. Rewrite every inbound ``[[old-slug]]`` wikilink under ``wiki_root``
       (excluding the canonical page itself) to ``target_slug``.
    5. TOMBSTONE the old source wiki files (issue athenaeum#716 — "a merge may
       destroy renderings, never observations"): stamp each with
       :func:`athenaeum.models.stamp_tombstone` (``status: folded``,
       ``folded_into: <target_path.stem>``, ``embedded: false``) IN PLACE, via
       ``git add`` (never ``git rm``, never ``Path.unlink()`` — the file
       stays on disk, body untouched, every other frontmatter key —
       including the source's own scope coordinate, "the narrow
       restatement tombstones with its scope noted" — preserved verbatim,
       because :func:`stamp_tombstone` COPIES the meta it is given rather
       than replacing it).
    6. Best-effort purge their vectors from the search index — unchanged;
       this is what keeps a tombstone non-polluting on day one rather than
       waiting for the next reindex to notice ``embedded: false``.
    7. Commit the fold itself as its own commit (Commit B), scoped to
       exactly the paths this fold touched.

    Issue athenaeum#2545: step 5's ``folded_into`` is stamped from
    ``target_path.stem`` — the canonical's own FILENAME identity, already
    resolved by the caller (see ``resolve_merge``'s ``resolve_target_page``
    call) — never from ``target_slug`` (``slugify(merge_target_name)``). For
    the real corpus shape ``<uid>-<slug>.md`` the two differ: ``target_slug``
    is the bare name-slug, which names no file, so a tombstone stamped with
    it is a dead redirect the moment a second page could ever share that
    name. ``target_path.stem`` always names the real file. For a bare-slug
    canonical (``<slug>.md``) the two coincide, so this is a no-op there.
    ``target_slug`` keeps its pre-existing meaning everywhere else in this
    function (alias/source-identity comparisons, the wikilink rewrite
    target, the pending-question entity key) — only the tombstone stamp
    changes.

    Returns ``{"ok": True, "folded_sources", "aliases_added",
    "links_rewritten", "link_details", "canonical_content_hash",
    "coordinates_widened", "widen_answers", "coordinates_kept"}`` on success,
    or ``{"ok": False, "error_code", "message"}`` when the step -1 preflight
    refuses. ``target_exists`` is unreachable from here by construction —
    the caller only takes this path
    for ``write_kind == "fold-into-existing"``, and athenaeum#421's
    proposal-time classification only assigns that write_kind when the slug
    already exists; this function does not re-check.

    Concurrency (issue athenaeum#947 AC3, extended by athenaeum#1170): this function
    performs real file mutation and git commits. It is reached via TWO
    callers of :func:`resolve_merge`:

    1. The answer applier (:mod:`athenaeum.decision_answers` -> this module's
       :func:`resolve_merge`). :func:`athenaeum._cmd_pending.cmd_ingest_answers`
       runs it after acquiring the CLI run lock (issue athenaeum#309,
       ``_cli_shared._acquire_or_exit``). An immediate apply of one answer
       takes that lock only when the verdict ledger is on.
    2. :func:`athenaeum.name_collisions.resolve_name_collisions`'s
       unambiguous-collision auto-merge branch (issue athenaeum#1170), called from
       :func:`athenaeum.librarian._run_name_collision_phase`, itself only
       reached from a non-``--dry-run`` :func:`athenaeum.librarian.run` —
       and :func:`athenaeum._cmd_run.cmd_run` only ever calls ``run()`` for a
       real (non-dry-run) invocation AFTER acquiring that identical run
       lock. A ``--dry-run`` invocation never reaches this function at all
       (:func:`athenaeum.name_collisions.resolve_name_collisions` short-
       circuits before any write when ``dry_run`` is true), so this branch
       always runs under the lock.

    The MCP ``resolve_merge`` tool (``mcp_server.py``) never calls this
    function directly: it writes a decision-answer file under ``raw/answers/``
    and, with ``apply="immediate"`` (the default), runs the applier on it.
    """
    wiki_path = store.directory("wiki", location=location)
    # Step -2 (issue athenaeum#2621): a fold rewrites the canonical, tombstones
    # each source and re-links siblings; refuse whole when any page it would
    # touch lives on a read-only surface.
    _ro_block = _read_only_preflight(
        [target_path, *pm.sources], wiki_path, op="fold", store=store, location=location
    )
    if _ro_block is not None:
        return {
            "ok": False,
            "error_code": _ro_block["error_code"],
            "message": _ro_block["message"],
        }

    # Read the PRE-EXISTING target's frontmatter first — its ``aliases:``
    # (accumulated by any prior fold) must survive the draft-body overwrite
    # in step 1 below, so this MUST happen before that write.
    prior_target_version: str | None = None
    try:
        read_prior, prior_target_version = read_text_versioned(target_path)
        prior_target_text = "" if read_prior is None else read_prior
    except READ_ERRORS:
        prior_target_text = ""
    prior_meta, _ = parse_frontmatter(prior_target_text)
    if not isinstance(prior_meta, dict):
        prior_meta = {}
    prior_aliases_list = aliases_of(prior_meta)
    existing_alias_slugs = {alias_key(a) for a in prior_aliases_list}

    # Step -1a (issue athenaeum#716): the target must not itself already be a
    # tombstone. This single check is BOTH fold-graph invariants at once —
    # acyclic (a live node has no outgoing `folded_into` edge, so nothing
    # can ever loop back to a live target; a cycle is only constructible by
    # folding INTO a page that is itself already mid-chain) and exactly-one-
    # live-canonical (a tombstone is, by definition, not the live canonical
    # of anything — designating it as a NEW fold target would create a
    # second claim of canonicity for whatever it already points to).
    if is_tombstone(prior_meta):
        return {
            "ok": False,
            "error_code": "fold_target_is_tombstone",
            "message": (
                f"{target_path} is already a tombstone (folded_into="
                f"{tombstone_target(prior_meta)!r}); refusing to fold more "
                "sources into a non-live canonical. Re-target the proposal "
                "at the live page this one was itself folded into."
            ),
        }

    # Step 2 (computed early, before any write) — folded-away source slugs,
    # excluding the canonical page reappearing among its own sources. Moved
    # ahead of step 1 (the numbering above is the SEMANTIC step order, not
    # this function's statement order) because Commit A below needs the
    # full set of about-to-change paths before any of them are touched.
    # Issue athenaeum#1642: the canonical page is excluded from the folded
    # set by PATH IDENTITY as well as by slug. The slug test alone assumes
    # the target lives at ``<target_slug>.md``; for the real corpus shape
    # ``<uid>-<slug>.md`` the stem slugifies to ``<uid>-<slug>``, so the
    # canonical page fell THROUGH the filter — into the delete list (caught
    # only by step 5's ``same_file`` defense-in-depth guard), into
    # ``folded_slugs`` as a self-alias, and into the wikilink rewrite, which
    # would have repointed real inbound ``[[<uid>-<slug>]]`` links at a slug
    # no file owns. Both tests are kept: the slug one is still the primary
    # guard for a bare-slug target, and it is the only one that works for a
    # source path that no longer exists on disk.
    def _is_canonical(src: str) -> bool:
        return slugify(Path(src).stem) == target_slug or same_file(
            Path(src), target_path
        )

    # athenaeum#4151: the merge queue stores a draft without its trailing line break.
    # Put it back before the draft is parsed or written, and refuse a draft no reader
    # could parse: writing it, or adding aliases on top of it, would turn the page's
    # own fields into body text. Checked before anything is written.
    draft_text = pm.draft_merged_body
    if draft_text and not draft_text.endswith("\n"):
        draft_text += "\n"
    if has_unreadable_frontmatter(draft_text) or has_stacked_frontmatter(draft_text):
        return {
            "ok": False,
            "error_code": "fold_unreadable_frontmatter",
            "message": (
                f"fold refused: the draft for {target_slug!r} opens with '---' but does "
                "not read as one frontmatter block (athenaeum#4151). Nothing was "
                "written. Fix the proposal's draft and re-approve."
            ),
            "resolved_block": None,
        }

    all_source_slugs = _source_slugs(pm.sources)
    canonical_slugs = {
        slugify(Path(src).stem) for src in pm.sources if _is_canonical(src)
    }
    canonical_slugs.add(target_slug)
    folded_slugs = [s for s in all_source_slugs if s not in canonical_slugs]
    folded_sources = [src for src in pm.sources if not _is_canonical(src)]

    # Step -1b (issue athenaeum#716): read every folded source's CURRENT
    # frontmatter up front (needed below for both the preflight and the
    # eventual tombstone stamp), and refuse if any is ALREADY a tombstone —
    # a tombstone's `folded_into` is set exactly once; re-pointing it at a
    # DIFFERENT canonical here would silently abandon its original fold
    # record and could manufacture a cycle this function has no way to
    # detect in general (the acyclic guarantee holds by construction only
    # because this is refused, not because it is checked exhaustively).
    source_texts: dict[str, str] = {}
    source_versions: dict[str, str | None] = {}
    source_metas: dict[str, dict[str, Any]] = {}
    for src in folded_sources:
        src_path = Path(src)
        try:
            read_text, source_versions[src] = read_text_versioned(src_path)
        except READ_ERRORS:
            read_text = None
        src_text = "" if read_text is None else read_text
        if read_text is None:
            source_versions[src] = None
        src_meta, _ = parse_frontmatter(src_text)
        if not isinstance(src_meta, dict):
            src_meta = {}
        source_texts[src] = src_text
        source_metas[src] = src_meta
        if is_tombstone(src_meta):
            return {
                "ok": False,
                "error_code": "fold_source_already_tombstoned",
                "message": (
                    f"{src_path} is already a tombstone (folded_into="
                    f"{tombstone_target(src_meta)!r}); refusing to re-fold "
                    "an already-folded page into a different canonical — "
                    "exactly one live canonical per fold set, and a "
                    "tombstone's folded_into is set once and never "
                    "overwritten."
                ),
            }

    # Step -1b.5 (issue athenaeum#2546, "honoured everywhere"): refuse the
    # fold outright when the canonical and any folded-away source -- or two
    # folded-away sources -- are linked by merge_rejected_with, directly or
    # through a fold chain (an entry naming one side's PRIOR identity,
    # reachable via that side's aliases:). This is the actual enforcement
    # point: the comparator's Gate 1 only ever sees ONE pair at a time and
    # would happily approve A+X and, separately, B+X, each uniting a
    # rejected A/B pair transitively once both land on X. Unconditional --
    # applies to an auto-applied fold exactly as to a human-approved one,
    # the same posture as the tombstone checks just above.
    def _rejection_facts(meta: dict[str, Any]) -> DeclaredRelationshipFacts:
        name = meta.get("name")
        if not isinstance(name, str):
            name = ""
        rejected_raw = meta.get("merge_rejected_with")
        rejected = [str(r) for r in rejected_raw] if isinstance(rejected_raw, list) else []
        aliases = aliases_of(meta)
        return DeclaredRelationshipFacts(name=name, merge_rejected_with=rejected, aliases=aliases)

    _rejection_members = [target_path, *[Path(s) for s in folded_sources]]
    _rejection_facts_list = [_rejection_facts(prior_meta)] + [
        _rejection_facts(source_metas[s]) for s in folded_sources
    ]
    _conflict = merge_rejection_conflict(_rejection_facts_list)
    if _conflict is not None:
        i, j = _conflict
        # Issue athenaeum#2546 review finding: this refusal must be
        # cooldown-aware, same as the wiki-dedupe clusterer
        # (athenaeum.prior_rulings.rejection_still_binds, issue
        # athenaeum#2077/#2107) -- otherwise it silently breaks the
        # reversible-verdict fold-on-duplicate auto-apply
        # (athenaeum.auto_apply): that path calls write_pending_merge
        # immediately followed by resolve_merge ("approve") for a pair the
        # comparator ALREADY freshly re-decided is a duplicate once the
        # cooldown lapsed (the pair loop lifts the stale stamp in-memory
        # before comparing) -- an unconditional refusal HERE would
        # re-litigate that already-settled question against the STALE
        # on-disk frontmatter and stick the fold forever.
        #
        # ``rejection_cooldown_lapsed`` is a plain BOOL, computed by the
        # CALLER via :func:`athenaeum.prior_rulings.rejection_still_binds`
        # -- the caller holds the resolved config that ruling needs, and
        # this function takes none. Every
        # current caller that passes `True` (athenaeum.auto_apply,
        # athenaeum.reasoning_screens, athenaeum.name_collisions,
        # athenaeum.decision_answers, the fold-question ratify path in
        # athenaeum._cmd_pending) has exactly two sources, so the pair it
        # already checked via `rejection_still_binds` IS the pair this
        # preflight would find -- this does not generalize to a 3+-source
        # fold with ONE lapsed pair among several, which stays refused
        # (fails closed) until a caller needs that shape. Defaults to
        # ``False`` (strict), so a caller that does not thread it through
        # keeps the exact pre-fix refusal.
        if not rejection_cooldown_lapsed:
            return {
                "ok": False,
                "error_code": "fold_rejected_pair",
                "message": (
                    f"{_rejection_members[i]} and {_rejection_members[j]} are linked "
                    "by merge_rejected_with (an operator previously rejected merging "
                    "them); refusing to fold them onto the same canonical page, "
                    "directly or through this fold chain. Revoke the link first "
                    "(athenaeum decisions revoke-merge-rejection) if the ruling no "
                    "longer applies."
                ),
            }

    # Step -1c (issue athenaeum#716): coordinate widening + the narrowing-
    # invariant refusal. Parse the draft's OWN frontmatter (it may carry
    # none at all) without writing anything to disk yet, compute the widest
    # coordinate covering {prior canonical, draft, every folded source} on
    # every separator dimension (reusing `widen_dimension`, never a second
    # implementation), patch that into the draft's frontmatter, and THEN
    # verify the result is not narrower than any folded source — refusing
    # the fold outright (nothing written, no commit taken) if it is.
    #
    # Issue athenaeum#2069, extended by athenaeum#2076: `_widen_over_metas` can
    # now raise `CoordinateWidenImpossible` — two sides that are genuinely
    # incompatible (HIERARCHY siblings; differing ENUM/IDENTITY values) —
    # rather than silently returning a value that LOOKS widened but still
    # fails the narrowing check below for the wrong reason. ANY proposal a
    # human has `approve`d — name-collision-scan (`NAME_COLLISION_RATIONALE_
    # PREFIX`), qualified-name scan (athenaeum#1577), wiki-dedupe cluster, or a
    # manually proposed fold — has already been through a human ruling that
    # the pages are the SAME real-world thing described at independently
    # compiled, differently-worded scopes; the proposal's ORIGIN does not
    # change that fold algebra (athenaeum#2076). For a human approval, this
    # function completes the widen itself: substitute the dimension's own
    # universal escape when `null_means` declares that safe, or raise a
    # pending decision and refuse with a distinct error code when it does
    # not (no silent re-refusal loop on the next `ingest-answers` tick).
    # ONLY a non-human (auto-applied — issue athenaeum#602's T2 auto-finalize,
    # athenaeum#1170's unambiguous-collision auto-merge, or the reversible-
    # verdict fold-on-duplicate auto-apply) fold keeps the pre-existing hard
    # refusal — the narrowing invariant is still the fold-bug detector it
    # was written to be for an apply no human has reviewed (see
    # TestCoordinateWidening in tests/test_merge_fold_write_paths.py).
    # Issue athenaeum#2083 (operator ruling 2026-10-22): the IDENTITY-kind
    # pick-one-and-alias shortcut just below applies to EVERY
    # `widen_path_eligible` fold, not only name-collision-scan proposals.
    # The earlier athenaeum#2076 rationale — that only a name-collision
    # detector carries an "identity guarantee" — is superseded: "A human
    # approving any fold has ruled the pages are the same thing; the
    # proposal class does not change that." The human `approve` IS the
    # identity ruling, so an opaque id mismatch on a qualified-name-scan /
    # wiki-dedupe-cluster / manual fold is resolved by picking one id and
    # aliasing the other, exactly as for a name-collision fold. The first
    # post-deploy `ingest-answers` pass (2026-10-22) refused 25 such
    # human-approved folds with `fold_widen_impossible` before this change.
    # The restriction remains only for a non-human fold through any other
    # detector, which still falls to the narrowing refusal below.
    # `widen_path_eligible` is true for
    # ANY human-approved fold (any rationale — athenaeum#2076 AC1) OR a
    # name-collision-scan fold even when it was auto-applied (issue
    # athenaeum#1170's unambiguous-collision auto-merge passes
    # `auto_applied=True` and has always taken this path — "auto applies
    # exactly as before" means precisely that, not a new refusal for a
    # class that never refused). A non-human apply through any OTHER
    # detector (T2 auto-finalize issue athenaeum#602, the fold-on-duplicate
    # reversible-verdict auto-apply) is neither, so it keeps hitting the
    # pre-athenaeum#2069 narrowing refusal below, unchanged.
    is_name_collision_fold = pm.rationale.startswith(NAME_COLLISION_RATIONALE_PREFIX)
    widen_path_eligible = human_approved or is_name_collision_fold
    try:
        draft_text, _ = _with_public_name(
            draft_text,
            str(prior_meta.get("name") or "").strip(),
            page_id=target_path.stem,
            store=store,
            location=location,
        )
    except UndecidedText as exc:
        return _held_refusal(exc)
    draft_meta, draft_body_text = parse_frontmatter(draft_text)
    if not isinstance(draft_meta, dict):
        draft_meta = {}
    widened_draft_meta = dict(draft_meta)
    # Issue athenaeum#2514 AC3: a STUB canonical — no frontmatter at all, or
    # an empty ``{}`` block — carries no coordinate on any dimension, so the
    # athenaeum#2115 AC3 rule below ("a human approve is the identity
    # ruling, so the canonical keeps its own class") has nothing to keep and
    # falls straight through to raising the widen question again. Six of the
    # eleven folds athenaeum#2115 was meant to unblock were stuck exactly
    # there. Backfill from the folded sources FIRST, here in the preflight,
    # so the repair reaches a fold that has never applied — the only kind
    # that can be stuck.
    # athenaeum#4541: the pages that become one, as they are before any backfill.
    merged_pages = [dict(prior_meta)] + [source_metas[s] for s in folded_sources]
    backfilled_coordinates = _backfill_stub_canonical_coordinates(
        prior_meta,
        [source_metas[s] for s in folded_sources] + [draft_meta],
        registry=registry,
        human_approved=human_approved,
    )
    if backfilled_coordinates:
        log.info(
            "fold-stub-canonical-backfill proposal=%s canonical=%s coordinates=%s "
            "— canonical page had no frontmatter to widen from",
            pm.id,
            target_slug,
            sorted(backfilled_coordinates),
        )
    coordinates_widened: dict[str, Any] = {}
    # Issue athenaeum#2071: dimension names resolved via the IDENTITY-kind
    # branch just below — the narrowing-invariant loop that follows this one
    # must NOT re-refuse these (a folded source's own differing opaque id is
    # deliberately preserved as an alias, not required to equal the
    # canonical's chosen id) — and the stale `fold_widen_impossible` pending
    # question athenaeum#2069 raised for each gets withdrawn once the whole
    # fold actually succeeds.
    identity_resolved_dimensions: dict[str, Any] = {}
    identity_aliases: list[str] = []
    # Issue athenaeum#2115: dimensions whose post-fold value is a deliberate
    # ruling rather than the algebraic widest, so the narrowing check below
    # must not re-refuse them (it demands equality for ENUM/IDENTITY and
    # ancestry for HIERARCHY, which a ruling never satisfies by design).
    #   * ``answered_dimensions`` — value + answer id from a human's answer to
    #     the widen question;
    #   * ``kept_dimensions`` — the canonical's own value kept on a
    #     human-approved fold, with the sources' differing values recorded.
    answered_dimensions: dict[str, tuple[str, str]] = {}
    kept_dimensions: dict[str, dict[str, Any]] = {}
    # Issue athenaeum#2514 AC4: set per iteration, for the dimensions this
    # fold settles WITHOUT a human. Any widen question still open on such a
    # dimension is moot the instant it is set — see the withdrawal at the
    # bottom of this loop for why that cannot wait for the fold to apply.
    settled_without_human = False
    for dimension in registry:
        if not dimension.separates:
            continue
        settled_without_human = False
        metas_in_order = [prior_meta, draft_meta] + [
            source_metas[s] for s in folded_sources
        ]
        if (
            dimension.kind == DimensionKind.INTERVAL
            and parsed_coordinate(dimension, draft_meta) is None
        ):
            # The draft is not a page: one without dates says nothing about them.
            metas_in_order.remove(draft_meta)
        try:
            widened_value = _widen_over_metas(dimension, metas_in_order)
            # Every side agreed, or widened cleanly into one covering
            # coordinate: nothing here for a human to adjudicate.
            settled_without_human = True
        except CoordinateWidenImpossible as exc:
            if widen_path_eligible and dimension.kind == DimensionKind.IDENTITY:
                # An opaque per-page identifier (``subject`` is the only
                # IDENTITY-kind dimension today, but this branches on the
                # KIND — a Dimension-registry property — rather than the
                # name string, so any future IDENTITY dimension gets the
                # same treatment) has no universal escape. But a
                # human-approved (or name-collision-scan) fold has already
                # been ruled the SAME real-world thing (athenaeum#2083), so
                # "what single id covers both?" has exactly one right answer:
                # the canonical's own concrete id when it has one (never
                # overridden by a differing source), else the
                # one concrete id a source carries. `parsed_coordinate`
                # already normalizes each IDENTITY dimension's own
                # "no real identity" sentinel (``undeterminable`` for
                # ``subject``, via `UNDETERMINABLE_SUBJECT`) to `None` —
                # generically, by kind, not by re-deriving that constant
                # here — so every OTHER concrete id collected below is a
                # genuine, asserted identity, never a degraded placeholder.
                concrete_values: list[Any] = []
                for m in metas_in_order:
                    v = parsed_coordinate(dimension, m)
                    if v is not None and v not in concrete_values:
                        concrete_values.append(v)
                canonical_concrete = parsed_coordinate(dimension, prior_meta)
                chosen = (
                    canonical_concrete
                    if canonical_concrete is not None
                    else (concrete_values[0] if concrete_values else None)
                )
                if chosen is not None:
                    widened_value = chosen
                    identity_resolved_dimensions[dimension.name] = chosen
                    identity_aliases.extend(v for v in concrete_values if v != chosen)
                    settled_without_human = True
                else:
                    # Every side the widen saw is the sentinel/null —
                    # CoordinateWidenImpossible requires two concrete,
                    # differing raw values, so this should be unreachable
                    # in practice. Fall through to the pre-existing
                    # pending-decision path below rather than ever writing
                    # a `None` coordinate.
                    widened_value = exc.value_a
            elif (
                human_approved
                and dimension.name == "memory-class"
                and isinstance(canonical_class := prior_meta.get("memory_class"), str)
                and canonical_class.strip()
            ):
                # Issue athenaeum#2115 AC3: the athenaeum#2083 rule for
                # ``subject`` extended to ``memory-class`` — a human approve
                # is the identity ruling, so a canonical that already carries
                # a class keeps it and the sources' differing values go to
                # provenance instead of a refusal nobody can answer. HUMAN
                # approvals only: a non-human (auto-applied) fold keeps the
                # hard refusal, and a canonical with NO class falls through
                # to the question below.
                widened_value = canonical_class
                settled_without_human = True
                kept_dimensions[dimension.name] = {
                    "kept": canonical_class,
                    "differing": sorted(
                        {
                            str(v)
                            for m in metas_in_order
                            if (v := m.get("memory_class")) not in (None, "")
                            and v != canonical_class
                        }
                    ),
                }
            elif widen_path_eligible and dimension.null_means == NullMeans.UNIVERSAL:
                widened_value = UNIVERSAL_MARKER
                settled_without_human = True
            elif widen_path_eligible:
                pending_path = wiki_path / "_pending_questions.md"
                # Issue athenaeum#2115: the closed answer set — every
                # distinct concrete value the canonical, the draft and the
                # folded sources carry (the two incompatible source values
                # plus the canonical's current one when it has one).
                candidates: list[str] = []
                for m in metas_in_order:
                    cv = coordinate_value(dimension, m)
                    if isinstance(cv, str) and cv.strip() and cv not in candidates:
                        candidates.append(cv)
                answered = _answered_widen_value(
                    pending_path, pm.id, dimension.name, candidates
                )
                if answered is not None:
                    # Issue athenaeum#2115 AC1: the operator answered this
                    # question — apply the fold with their value.
                    widened_value = answered[0]
                    answered_dimensions[dimension.name] = answered
                else:
                    widen_question = (
                        f"Fold of {target_slug!r} cannot auto-widen its "
                        f"{dimension.name!r} coordinate — what should the "
                        "canonical's value be?"
                    )
                    # Seer review on Kromatic-Innovation/athenaeum#2076
                    # (Kromatic-Innovation/athenaeum#2081): a refused fold
                    # does NOT consume the approval, so `ingest-answers` retries
                    # it every tick. Without this guard each tick appended one
                    # more identical block to _pending_questions.md. Raise the
                    # question once; while an UNRESOLVED block with this exact
                    # question text is open, just refuse again.
                    if not any(
                        not pq.answered
                        for pq in widen_questions_for(pending_path, pm.id, dimension.name)
                    ):
                        raise_question(
                            store,
                            None,
                            pending_path,
                            question=widen_question,
                            context=(
                                # Issue athenaeum#2076: a one-line, single-sentence
                                # context — never the raw `pm.rationale` verbatim,
                                # which can be multi-line for a wiki-dedupe-cluster
                                # proposal and would corrupt this sidecar's
                                # single-field-per-line block format.
                                f"Human-approved fold (proposal {pm.id}) into "
                                f"{target_slug!r} found incompatible {dimension.name!r} "
                                f"values ({exc.value_a!r} vs {exc.value_b!r}) across "
                                "the folded sources that cannot be automatically "
                                "widened into a single covering coordinate. Answer "
                                "with the value the canonical page's coordinate "
                                "should take; the approved fold then applies on the "
                                "next ingest-answers run. "
                                + WIDEN_CANDIDATES_LABEL
                                + json.dumps(candidates, ensure_ascii=False)
                            ),
                            entity=target_slug,
                            source=str(target_path),
                            proposal=pm.id,
                        )
                    return {
                        "ok": False,
                        "error_code": "fold_widen_impossible",
                        "message": (
                            f"fold refused: cannot auto-widen {dimension.name!r} "
                            f"across folded sources ({exc.value_a!r} vs "
                            f"{exc.value_b!r}); a pending decision has been raised "
                            "in _pending_questions.md — answer that instead of "
                            "re-approving this proposal unchanged, or ingest-answers "
                            "will keep refusing it identically on every tick."
                        ),
                        "proposal_id": pm.id,
                        "dimension": dimension.name,
                        "value_a": _json_safe_coordinate(exc.value_a),
                        "value_b": _json_safe_coordinate(exc.value_b),
                    }
            else:
                # Issue athenaeum#2076: neither a name-collision-scan
                # proposal NOR a human-approved fold of any other class —
                # i.e. a non-human auto-apply (T2 auto-finalize issue
                # athenaeum#602, the fold-on-duplicate reversible-verdict
                # auto-apply) through a detector other than issue athenaeum#1170's
                # name-collision scan. Preserve the pre-athenaeum#2069 narrowing
                # refusal for this case. Use the widest value
                # `_widen_over_metas` DID manage to accumulate
                # before hitting the incompatible pair (`exc.value_a` — the
                # running fold, never the draft's own possibly-absent
                # coordinate, which would under-report what was already
                # folded and let an absent-coordinate pass trivially
                # through `_coordinate_is_at_least_as_wide`). This is
                # itself still narrower than the offending source by
                # construction (that is WHY `widen_dimension` raised), so
                # the narrowing-invariant loop below correctly refuses with
                # `fold_narrows_coordinate`, exactly as before athenaeum#2069.
                widened_value = exc.value_a
        current_value = (
            parsed_coordinate(dimension, draft_meta)
            if dimension.kind == DimensionKind.INTERVAL
            else coordinate_value(dimension, draft_meta)
        )
        if widened_value != current_value:
            write_coordinate(widened_draft_meta, dimension, widened_value)
            coordinates_widened[dimension.name] = _json_safe_coordinate(widened_value)
        if settled_without_human:
            # Issue athenaeum#2514 AC4: withdraw HERE, per dimension, not
            # after the fold completes. "Does this dimension still need a
            # human?" is answered now and is independent of whether the
            # fold goes on to apply — the end-of-function withdrawal only
            # ever ran for a fold that applied, so a fold refused on a
            # LATER dimension stranded this one's question indefinitely.
            # Idempotent and best-effort (see the helper): a dimension with
            # no open question is a no-op, and an ANSWERED question is left
            # alone for the answer read-back to consume.
            _withdraw_stale_widen_question(
                wiki_path / "_pending_questions.md",
                target_slug,
                dimension.name,
                widened_value,
                pm.id,
            )

    for dimension in registry:
        if not dimension.separates:
            continue
        if dimension.name in answered_dimensions or dimension.name in kept_dimensions:
            # Issue athenaeum#2115: a human's answer, or the canonical's own
            # value kept on a human-approved fold, is a ruling — see the
            # declarations above.
            continue
        if dimension.name in identity_resolved_dimensions:
            # Issue athenaeum#2071: this dimension's post-fold value was
            # DELIBERATELY chosen as the canonical's (or the one source's)
            # concrete opaque id rather than required to equal every
            # source's own — a differing source id is preserved as an
            # alias (see `identity_aliases` below), not a narrowing bug.
            # `_coordinate_is_at_least_as_wide`'s IDENTITY branch demands
            # exact equality, which this case never satisfies by design.
            continue
        for src in folded_sources:
            if not _coordinate_is_at_least_as_wide(
                dimension, widened_draft_meta, source_metas[src]
            ):
                canonical_value = (
                    parsed_coordinate(dimension, widened_draft_meta)
                    if dimension.kind == DimensionKind.INTERVAL
                    else coordinate_value(dimension, widened_draft_meta)
                )
                source_value = (
                    parsed_coordinate(dimension, source_metas[src])
                    if dimension.kind == DimensionKind.INTERVAL
                    else coordinate_value(dimension, source_metas[src])
                )
                return {
                    "ok": False,
                    "error_code": "fold_narrows_coordinate",
                    "message": (
                        f"fold refused: canonical {target_slug!r}'s post-fold "
                        f"{dimension.name!r} coordinate "
                        f"({canonical_value!r}) would be narrower than "
                        f"folded source {src!r}'s ({source_value!r}) — "
                        "coordinates widen on a fold, they never narrow "
                        "(silent scope collapse is a fold bug by "
                        "definition). If these are meant to diverge, "
                        "specialize a new narrow claim instead of narrowing "
                        "the canonical."
                    ),
                    "proposal_id": pm.id,
                    "dimension": dimension.name,
                    "value_a": _json_safe_coordinate(canonical_value),
                    "value_b": _json_safe_coordinate(source_value),
                }

    _keep_longest_lived_expiry(widened_draft_meta, merged_pages)
    if widened_draft_meta != draft_meta:
        effective_draft_body = (
            render_frontmatter(widened_draft_meta) + draft_body_text
            if widened_draft_meta
            else draft_body_text
        )
    else:
        effective_draft_body = draft_text

    # --- Commit A: provenance snapshot, BEFORE any write below (issue
    # athenaeum#947). Stages exactly the target page (about to be
    # overwritten in step 1) and every folded-away source (about to be
    # deleted in step 5) with a SCOPED pathspec — never `git add -A` — so an
    # operator's OTHER pre-staged/modified content elsewhere in the
    # knowledge repo can never be swept into this commit under a misleading
    # "provenance snapshot" message (the exact concern
    # ``decay_sweep.apply_sweep`` documents for its own commit).
    # Commits only when something is ACTUALLY staged (`git diff --cached
    # --quiet` returncode != 0) — the common case where the target/sources
    # are already fully committed from a prior run is a legitimate no-op,
    # not an error.
    # --- Undo copies (athenaeum#3619): every folded-away source's page goes to the
    # shared undo area BEFORE any write below, on every storage medium. Step 5 then
    # leaves only the redirect stub in the tree. A copy that cannot be written refuses
    # the whole fold here, with nothing touched (copy-then-remove, never remove-without-
    # copy). A source that is not a regular file (it is never tombstoned) has nothing to
    # copy.
    fold_undo_ids: dict[str, str] = {}
    # The undo copies go to *store*'s undo area: the store is the knowledge root, for
    # its default wiki and for a surface's wiki alike (athenaeum#3919).
    for src in folded_sources:
        src_file = Path(src)
        if same_file(src_file, target_path) or not is_file(src_file):
            continue
        try:
            fold_undo_ids[src] = _stash_fold_source(store, src_file, cache_dir)
        except FoldBodyUndoError as exc:
            return {
                "ok": False,
                "error_code": "fold_undo_unwritable",
                "message": (
                    f"{exc}. Refusing to fold: the page's body must reach the undo "
                    "area before the tombstone replaces it. Nothing was written."
                ),
                "resolved_block": None,
            }

    # athenaeum#4151: file the surviving page's pre-image too, so unfolding the last
    # folded page can put it back exactly as it was.
    canonical_pre_fold_undo: str | None = None
    if folded_sources and is_file(target_path):
        try:
            canonical_pre_fold_undo = _stash_fold_source(store, target_path, cache_dir)
        except FoldBodyUndoError as exc:
            return {
                "ok": False,
                "error_code": "fold_undo_unwritable",
                "message": f"{exc}. Refusing to fold. Nothing was written.",
                "resolved_block": None,
            }

    repo_root_resolved = resolved_path(repo_root)
    snapshot_rel_paths: list[str] = []
    for p in (target_path, *[Path(s) for s in folded_sources]):
        try:
            snapshot_rel_paths.append(str(resolved_path(p).relative_to(repo_root_resolved)))
        except ValueError:
            # Outside repo_root -- cannot be captured by a git snapshot.
            # Step 5 below applies the identical relative_to() check before
            # deleting, so a path that fails here is also never deleted.
            continue
    repo = storage.repository(repo_root)
    if snapshot_rel_paths and repo is not None:
        _commit_scoped(
            repo,
            snapshot_rel_paths,
            f"librarian: fold provenance snapshot ({target_slug}) (athenaeum#947)",
        )

    # athenaeum#4151: the bytes to put back if the alias step below refuses.
    prior_target_bytes = None if prior_target_version is None else read_file_bytes(target_path)

    # athenaeum#3999: the folded pages and the canonical are one subject, so a value
    # cleared on any of them stays cleared on the page written below.
    from_pages = [
        storage.clear_page_ref(prior_meta.get("uid"), target_path.stem),
        *(
            storage.clear_page_ref(meta.get("uid"), Path(src).stem)
            for src, meta in source_metas.items()
        ),
    ]
    one_page = storage.clear_page_ref(draft_meta.get("uid"), target_path.stem)
    storage.carry_clears(store, from_pages, one_page, location=location)

    # Step 3 — alias map, deduped. The draft body just written in step 1 may
    # carry its OWN frontmatter (a merge draft can legitimately open with
    # one) — that becomes the base we add aliases: onto, with the prior
    # target's aliases: carried forward first so a second fold accumulates
    # rather than resetting.
    prior_rejected_raw = prior_meta.get("merge_rejected_with")
    carried_rejections = (
        [str(r) for r in prior_rejected_raw] if isinstance(prior_rejected_raw, list) else []
    )
    for src in folded_sources:
        src_rejected_raw = source_metas[src].get("merge_rejected_with")
        if isinstance(src_rejected_raw, list):
            carried_rejections.extend(str(r) for r in src_rejected_raw)
    self_identity_slugs = {target_slug} | {slugify(s) for s in folded_slugs}
    carried_rejections = [
        r for r in carried_rejections if slugify(r) not in self_identity_slugs
    ]

    # athenaeum#4151: a source's own aliases (from an earlier fold into it) come along,
    # or they are lost with the page. Not the surviving page's own name or slug.
    own_names = [target_slug, target_path.stem] + [
        str(m.get("name") or "") for m in (prior_meta, draft_meta)
    ]
    own_keys = {alias_key(name) for name in own_names if name}
    source_aliases = [
        alias
        for src in folded_sources
        for alias in aliases_of(source_metas[src])
        if alias_key(alias) not in own_keys
    ]
    granted_aliases = folded_slugs + identity_aliases + source_aliases

    def _with_aliases(current_text: str) -> str:
        """*current_text* with the fold's aliases and carried rejections merged in."""
        if has_unreadable_frontmatter(current_text):
            raise UnreadableFrontmatterError(
                f"{target_path} opens with '---' but has no readable frontmatter; "
                "refusing to stack a second block on it (athenaeum#4151)"
            )
        current_meta, current_body = parse_frontmatter(current_text)
        if not isinstance(current_meta, dict):
            current_meta = {}
        carried_meta = add_aliases_to_frontmatter(
            current_meta, list(prior_aliases_list)
        )
        # Issue athenaeum#2071: a folded source's differing opaque-identifier
        # value (``identity_aliases``, collected in the widen loop above) goes
        # into the SAME ``aliases:`` frontmatter list as a folded source's
        # name slug — the existing alias mechanism, reused rather than a new
        # frontmatter key, so an inbound reference by either the page's name
        # or its superseded subject id still resolves to the canonical.
        merged_meta = add_aliases_to_frontmatter(carried_meta, granted_aliases)
        # Issue athenaeum#2546 AC2 ("carried through folds"): the canonical
        # keeps its OWN merge_rejected_with (read from prior_meta -- the draft
        # body just overwritten into target_path in step 1 may carry none at
        # all), and any merge_rejected_with a folded-away source held is
        # merged into it too. Self-references are stripped (above): an entry
        # naming the canonical itself, or naming one of THIS SAME fold's other
        # sources, is moot the instant both land on the one surviving page --
        # a page cannot be recorded as rejecting a merge with itself.
        merged_meta = add_merge_rejected_with_to_frontmatter(merged_meta, carried_rejections)
        if merged_meta != current_meta:
            return render_frontmatter(merged_meta) + current_body
        return current_text

    # athenaeum#4000: the page as both steps leave it, asked about before the first of them.
    with contextlib.suppress(UnreadableFrontmatterError):  # refused below
        final = _with_aliases(effective_draft_body)
        if store.would_hold(target_path, final.encode("utf-8")):
            return _held_refusal(
                "the merged page, or a name or alias of it, would get a value a privacy rule "
                "flags and nobody has decided about"
            )

    # Step 1 — write the merged (coordinate-widened) draft body to the
    # canonical target.
    # The write replaces only the version the aliases above were read from: a page
    # edited since is not overwritten with a draft built on its older text. This
    # is the first mutation of the fold, so refusing here changes nothing.
    try:
        step_one_version = write_text(
            target_path,
            effective_draft_body,
            expect=ANY if prior_target_version is None else prior_target_version,
        )
    except storage.HeldPublicWrite as exc:
        return _held_refusal(exc)
    except ConflictError:
        return {
            "ok": False,
            "error_code": "fold_target_changed",
            "message": (
                f"fold target {target_path} changed while the fold was being "
                "prepared; nothing was written. Re-run the merge."
            ),
            "resolved_block": None,
        }

    try:
        target_text, target_version = read_text_versioned(target_path)
        if target_text is None:
            raise FileNotFoundError(2, "No such file or directory", str(target_path))
        final_target_text = _with_aliases(target_text)
        if final_target_text != target_text:

            def _replan_aliases(current_text: str) -> str | None:
                # The page changed since step 1: merge the aliases into it as it is now.
                nonlocal final_target_text
                replanned = _with_aliases(current_text)
                final_target_text = replanned
                return None if replanned == current_text else replanned

            write_or_replan(target_path, final_target_text, target_version, _replan_aliases)
    except (UnreadableFrontmatterError, storage.HeldPublicWrite) as exc:
        # athenaeum#4151: the page as stored cannot take the aliases. Put the
        # canonical back, unless someone else has edited it since step 1. Compared by
        # the version step 1's write returned, never by a re-read of the page.
        restored = False
        if prior_target_bytes is not None:
            door, name = file_door(target_path)
            try:
                door.put(name, prior_target_bytes, expect=step_one_version)
                restored = True
            except ConflictError:
                pass
        return {
            "ok": False,
            "error_code": (
                "held_for_privacy"
                if isinstance(exc, storage.HeldPublicWrite)
                else "fold_unreadable_frontmatter"
            ),
            "message": (
                f"fold refused: {exc}. "
                + (
                    "The canonical page was put back as it was."
                    if restored
                    else "The canonical page was left as it is; check it."
                )
            ),
            "resolved_block": None,
        }
    added: dict[str, str] = {}
    for alias in granted_aliases:
        key = alias_key(alias)
        if key not in existing_alias_slugs:
            added.setdefault(key, alias)
    aliases_added = list(added.values())

    # Issue athenaeum#716: the canonical's post-fold content hash, taken
    # HERE — after the step-1 body write and the step-3 alias write, not
    # before — is the comparison basis a later ``unfold`` (lane 716-C) uses
    # to decide direct-unfold vs queued-diff-proposal.
    #
    # athenaeum#3225: hashed from the page AS STORED (re-read after the writes), not
    # from the text given -- a screened write may store other bytes than it was given.
    stored_target_text, _ = read_text_versioned(target_path)
    canonical_content_hash = content_hash(
        final_target_text if stored_target_text is None else stored_target_text
    )
    canonical_aliases = aliases_of(parse_frontmatter(final_target_text)[0])
    storage.carry_put_back(store, from_pages, one_page, final_target_text)

    # Step 4 — rewrite inbound wikilinks pointing at any folded slug.
    # ``touched`` collects the exact sibling paths modified (a-priori
    # unknown — could be any page under ``wiki_root``) so Commit B below
    # can scope its pathspec to them instead of guessing (issue athenaeum#947).
    # ``link_details`` collects the per-link (path, from_slug, to_slug) the
    # merge-provenance ledger needs to be reversal-sufficient (issue athenaeum#716).
    rewritten_touched: list[Path] = []
    link_details: list[dict[str, str]] = []
    links_rewritten = rewrite_inbound_wikilinks(
        store,
        folded_slugs,
        target_slug,
        location=location,
        skip=target_path,
        touched=rewritten_touched,
        link_details=link_details,
    )

    # Step 5 — TOMBSTONE the old source wiki files (issue athenaeum#716 — "a
    # merge may destroy renderings, never observations"). Never a
    # ``git rm``, never a bare ``Path.unlink()``: the file stays on disk,
    # ``git add`` stages the IN-PLACE frontmatter edit regardless of
    # whether the source was already tracked (unlike a delete, a modify-or-
    # create add needs no tracked/untracked fallback branch at all).
    tombstoned_paths: list[str] = []
    tombstone_staged_rel: list[str] = []
    for src in folded_sources:
        src_path = Path(src)
        try:
            # Issue athenaeum#748: never tombstone a source whose resolved path
            # IS the canonical target page, even if it slipped past the
            # slug-based ``folded_sources`` filter above (e.g. a differently
            # -spelled path that resolves to the same file). The slug filter
            # is the primary guard; this path-equality check is defense in
            # depth so no code path can tombstone the page being folded into.
            if same_file(src_path, target_path):
                continue
            if not is_file(src_path):
                continue
            try:
                rel_src = str(resolved_path(src_path).relative_to(repo_root_resolved))
            except ValueError:
                log.warning(
                    "pending_merges: folded source %s is outside git repo %s; "
                    "skipping tombstone (git-only modification cannot be "
                    "guaranteed)",
                    src_path,
                    repo_root,
                )
                continue
            # Issue athenaeum#2545: stamp the canonical's resolved FILE
            # identity (``target_path.stem``), not ``target_slug`` (the
            # bare name-slug) — see the function docstring. For a bare-slug
            # canonical the two are identical, so this is a no-op there.
            stamped_meta = stamp_tombstone(source_metas[src], target_path.stem)
            _, src_body = parse_frontmatter(source_texts[src])
            # Athenaeum#3619: the tree keeps only the redirect stub; the body lives
            # in the undo area under the id recorded on the stub. A source with no
            # undo copy (none could be taken) keeps its body, as before.
            stub_id = fold_undo_ids.get(src)
            if stub_id is not None:
                stamped_meta = _fold_stub_meta(stamped_meta, stub_id)
                src_body = ""

            def restamp(
                current: str, _src: Path = src_path, _had_stub: bool = stub_id is not None
            ) -> str | None:
                if has_unreadable_frontmatter(current):
                    raise UnreadableFrontmatterError(
                        f"{_src} opens with '---' but has no readable frontmatter"
                    )
                # The source changed since the preflight read: stamp the tombstone
                # onto the page as it is now (a page folded away meanwhile stays).
                fresh_meta, fresh_body = parse_frontmatter(current)
                if not isinstance(fresh_meta, dict):
                    fresh_meta = {}
                if is_tombstone(fresh_meta):
                    return None
                tombstone = stamp_tombstone(fresh_meta, target_path.stem)
                if _had_stub:
                    # The earlier copy predates the edit that raced this write, so
                    # copy the page as it is now; if that fails, keep its body.
                    try:
                        tombstone = _fold_stub_meta(
                            tombstone, _stash_fold_source(store, _src, cache_dir)
                        )
                        fresh_body = ""
                    except FoldBodyUndoError as exc:
                        log.warning("pending_merges: %s", exc)
                return render_frontmatter(tombstone) + fresh_body

            write_or_replan(
                src_path,
                render_frontmatter(stamped_meta) + src_body,
                source_versions[src],
                restamp,
            )
            tombstone_staged_rel.append(rel_src)
            tombstoned_paths.append(src)
        except (OSError, UnreadableFrontmatterError) as exc:
            log.warning(
                "pending_merges: could not tombstone folded source %s: %s",
                src_path,
                exc,
            )

    # Step 6 — best-effort vector purge for the tombstoned slugs (unchanged
    # — this is what keeps a tombstone non-polluting on day one rather than
    # waiting for the next reindex to notice ``embedded: false``).
    _purge_vector_ids(
        [
            s
            for s in folded_slugs
            if any(slugify(Path(p).stem) == s for p in tombstoned_paths)
        ],
        cache_dir=cache_dir,
        search_backend=search_backend,
        embedding_model=embedding_model,
    )

    # --- Commit B: the fold itself, as its own commit (issue athenaeum#947).
    # `git add` the target page (rewritten in steps 1/3), any wikilink-
    # rewritten siblings (step 4), and every tombstoned source (step 5) —
    # each a SPECIFIC path, never a directory-wide or repo-wide add, so this
    # commit cannot silently absorb unrelated dirty state either.
    add_rel_paths = list(
        dict.fromkeys(
            [str(resolved_path(target_path).relative_to(repo_root_resolved))]
            + [
                str(resolved_path(p).relative_to(repo_root_resolved))
                for p in rewritten_touched
            ]
            + tombstone_staged_rel
        )
    )
    if add_rel_paths and repo is not None:
        folded_slug_desc = ", ".join(folded_slugs) if folded_slugs else "(none)"
        _commit_scoped(
            repo,
            add_rel_paths,
            f"librarian: fold {folded_slug_desc} into {target_slug} (athenaeum#947)",
        )

    # Issue athenaeum#2071's post-success withdrawal of the IDENTITY-resolved
    # dimensions' stale questions used to live here. Issue athenaeum#2514 AC4
    # moved it into the widen loop itself, which runs strictly earlier and
    # covers a superset of the same dimensions — its premise ("a fold that
    # ends up refused for an UNRELATED reason never withdraws a question
    # that is still live") was exactly backwards: a question on a dimension
    # this fold has already settled is not live, and keeping it open was
    # what stranded 12 of them for three weeks.
    #
    # Issue athenaeum#2115 AC4: the fold applied, so EVERY still-open widen
    # question naming this proposal (any dimension) is moot — withdraw it as
    # superseded. Answered ones are left alone (their answer was consumed).
    withdraw_widen_questions_for_proposals(
        wiki_path / "_pending_questions.md", [pm.id], "was applied"
    )

    return {
        "ok": True,
        "folded_sources": tombstoned_paths,
        "link_details": link_details,
        "canonical_content_hash": canonical_content_hash,
        "canonical_aliases": canonical_aliases,
        "canonical_pre_fold_undo": canonical_pre_fold_undo,
        "canonical_text_sha256": hashlib.sha256(read_file_bytes(target_path)).hexdigest(),
        "coordinates_widened": coordinates_widened,
        "widen_answers": {d: qid for d, (_v, qid) in answered_dimensions.items()},
        "coordinates_kept": kept_dimensions,
        "aliases_added": aliases_added,
        "links_rewritten": links_rewritten,
    }


#: ``resolve_merge`` error code for a merge across two surfaces (athenaeum#2619).
CROSS_STORE_MERGE_ERROR_CODE = "cross_store_merge"


_P = ParamSpec("_P")


#: The longest whole path every supported system can hold (macOS; Linux allows more).
_MAX_PATH_BYTES = 1023


def _usable_name(source: str, wiki_path: Path) -> bool:
    """Whether *source*, read under *wiki_path* when relative, can name a file at all."""
    name = Path(source).name
    return (
        name not in ("", "..")
        and "\\" not in name
        and "\x00" not in source
        and all(len(os.fsencode(part)) <= 255 for part in Path(source).parts)
        and len(os.fsencode(wiki_path / source)) <= _MAX_PATH_BYTES
    )


def _holding_sources(fn: Callable[_P, dict]) -> Callable[_P, dict]:
    """Run *fn* holding each file it pins to where it was checked; one that moved
    since refuses the whole decision, and the proposal stays pending."""

    @functools.wraps(fn)
    def run(*args: _P.args, **kwargs: _P.kwargs) -> dict:
        with storage.checked_files() as seen:
            try:
                result = fn(*args, **kwargs)
            except ConflictError:
                if not seen.moved:
                    raise
            else:
                if not seen.moved:
                    return result
        done = ", ".join(dict.fromkeys(seen.written))
        left = f"already written: {done}" if done else "nothing was applied"
        return {
            "ok": False,
            "error_code": "source_moved",
            "message": f"{seen.moved[0]} moved since it was checked; {left}",
            "resolved_block": None,
        }

    return run


@_holding_sources
def resolve_merge(
    merges_path: Path,
    merge_id: str,
    decision: Literal["approve", "reject", "attach-as-subpage"],
    note: str = "",
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    cache_dir: Path | None = None,
    search_backend: str | None = None,
    embedding_model: str | None = None,
    auto_applied: bool = False,
    accept_loss: bool = False,
    registry: DimensionRegistry = DEFAULT_REGISTRY,
    answered_at: str | None = None,
    rejection_cooldown_lapsed: bool = False,
    by_person: bool = True,
) -> dict:
    """Mark a pending-merge block as resolved.

    ``by_person=False`` says that an agent, or somebody unknown, gave the
    decision. Such an approval, like one with ``auto_applied``, is refused with
    ``settled_without_a_person`` while :func:`athenaeum.triage_settled.held_by`
    holds one of the pages (athenaeum#4361). It is refused with ``merge_undone_before``
    when it would make pages one again whose merge was undone (athenaeum#4462).

    ``answered_at`` (issue athenaeum#1990): the decision-time metric's
    resolution timestamp, forwarded to :func:`_rewrite_block_resolved`.
    Defaults to the current instant when not supplied.

    ``rejection_cooldown_lapsed`` (issue athenaeum#2546 review finding, on a
    ``"fold-into-existing"`` approve only): forwarded to
    :func:`_apply_fold_into_existing`'s ``merge_rejected_with`` preflight —
    a plain bool, not a config knob this function resolves itself: the
    caller holds the resolved config the ruling needs. Defaults to
    ``False`` (strict), so every pre-existing caller that does not pass it
    keeps the exact pre-athenaeum#2546 refusal. A caller with exactly two
    sources and a resolved config in scope (``athenaeum.auto_apply``,
    ``athenaeum.reasoning_screens``, ``athenaeum.name_collisions``,
    ``athenaeum.decision_answers``, the fold-question ratify path in
    ``athenaeum._cmd_pending``) computes it via
    :func:`athenaeum.prior_rulings.rejection_still_binds` over its own two
    paths and passes ``not rejection_still_binds(...)`` through, so a
    lapsed rejection does not block a fold the comparator has ALREADY
    freshly re-decided should happen — see the issue athenaeum#2546 review
    finding for the auto-apply regression this closes.

    Args:
        merges_path: Path to ``_pending_merges.md``.
        merge_id: Id returned by :func:`athenaeum.pending_merges.list_pending_merges`.
        auto_applied: Issue athenaeum#602. When ``True``, this ``"approve"`` is being
            finalized by an automatic path, NOT by a human — callers such as
            :func:`athenaeum.name_collisions.resolve_name_collisions` pass
            ``True``. This
            reuses the existing approve-time fold/write mechanics byte for
            byte (no second write path); the only effect is two durable
            markers: a ``**Auto-applied**: true`` line in the resolved block
            (human-readable, in the wiki sidecar itself) and
            ``auto_applied: true`` on the provenance ledger record (queryable
            via ``athenaeum decisions provenance``). Ignored (has no effect) on
            ``decision="reject"`` — there is no such thing as an
            "auto-applied reject". Defaults to ``False`` so every existing
            caller (the human MCP/CLI approve path) is byte-identical to
            before this parameter existed.
        decision: ``"approve"`` dispatches on the proposal's ``write_kind``
            (issue athenaeum#421 classification, issue athenaeum#425 write paths):

            - ``"create-merged"`` (unchanged behavior): writes
              ``wiki/<target-slug>.md`` (or under ``wiki_root`` when
              supplied) with ``draft_merged_body``. Fails closed with
              ``target_exists`` if the slug is already taken — including a
              MISCLASSIFIED create-kind proposal, as defense in depth.
            - ``"fold-into-existing"``: the target slug is the CANONICAL
              existing page; sources fold INTO it. Writes a coordinate-
              widened ``draft_merged_body`` to the existing target, rewrites
              every inbound ``[[old-slug]]`` wikilink under ``wiki_root`` to
              the canonical slug, adds the folded-away source slugs to the
              canonical page's ``aliases:`` frontmatter (deduped),
              TOMBSTONES the old source wiki files in place (issue athenaeum#716
              — ``status: folded`` / ``folded_into: <slug>`` / ``embedded:
              false``; never deleted), and (when ``cache_dir`` +
              ``search_backend="vector"`` are supplied) purges their
              vectors from the vector store. ``target_exists`` is
              unreachable here for a correctly-classified proposal — the
              precheck at proposal time (`_classify_merge_write_kind`)
              already confirmed the slug exists. Issue athenaeum#947: the
              tombstone step (and the target-page overwrite before it) is
              refused with ``no_git_repo`` — no file is touched, the
              checkbox is not flipped — unless ``wiki_root`` resolves
              (via ``git rev-parse --show-toplevel``) inside a git
              repository. The tombstone itself no longer NEEDS git to be
              recoverable (the page is never removed), but the gate is kept
              exactly as-is — it still protects the body overwrite and the
              inbound-link rewrite the same way it always has (README.md's
              recovery guarantee). When it does resolve, the fold lands as
              TWO commits: a provenance snapshot of the target + sources
              taken before any write, then the fold itself. This gate
              applies ONLY to ``fold-into-existing`` — ``create-merged``
              touches nothing else and is unaffected.

            Either way, on success a provenance record is appended (see
            :func:`athenaeum.merge_provenance.record_merge_provenance`) naming
            the canonical slug, source paths, merge id, and write_kind.
            The source memories are NOT archived/deleted for
            ``create-merged`` — the human reviews the wiki write before any
            source change; ``fold-into-existing`` TOMBSTONES the (wiki-tree)
            source files in place (issue athenaeum#716 — never deleted) as part
            of consolidation, since the merge target already existed and
            review has already happened at approval time.

            ``"reject"`` flips the checkbox and writes an honest,
            non-directional ``merge_rejected_with:`` declaration into the
            first source memory (issue athenaeum#715 — NEVER a ``refines:``
            declaration; a rejection is not a specialization claim) so
            the detector's declared-pair short-circuit suppresses the
            pair on future runs via the distinct
            ``"declared-merge-rejection"`` rationale.

            ``"attach-as-subpage"`` (issue athenaeum#2539 — a fold decision's
            third outcome besides merge/reject): folds nothing and writes
            no tombstone. Sets the parent/child relation between the
            proposal's target page (parent) and its other source page
            (child) through :func:`athenaeum.page_relations.set_relation`,
            with ``via="fold"`` — deliberately NOT ``via="attach"``, because
            this attach arose from a fold decision read at a different page
            size (issue athenaeum#1581's ruling that consolidate and
            decompose are one decision), and athenaeum#2538 keeps a
            ``via: fold`` child visible in entity listings by default where
            a ``via: split`` child is hidden. Refused — with a reason, the
            checkbox left unflipped, the item still pending — when: the
            proposal's target name does not resolve to an existing page
            (``attach_target_missing``); the proposal does not carry
            exactly one OTHER source besides the target
            (``attach_source_ambiguous``); either page is unreadable or
            carries no ``uid:`` (``attach_source_unreadable`` /
            ``attach_target_unreadable`` / ``attach_uid_missing``); or
            :func:`set_relation` itself refuses the relation
            (``attach_relation_refused`` — a second, different parent; a
            cycle; a third nesting level; or an inactive target). On
            success, a provenance record is appended naming
            ``write_kind="attach-as-subpage"``.
        note: Optional human note attached to the decision block.
        store: The store whose wiki holds *merges_path* (with *location*, the
            location of it, when that is not the default wiki). Required
            (athenaeum#3919): the store is no longer resolved from the directory
            ``merges_path.parent``.
        cache_dir: Optional search-index cache dir. When supplied together
            with ``search_backend="vector"``, a ``fold-into-existing``
            approve purges the tombstoned sources' vectors from the store
            (issue athenaeum#425 embedding hygiene). ``None`` (default) skips the
            purge — vector hygiene is opportunistic, never a hard
            dependency of resolving a merge.
        search_backend: The configured search backend name (``"vector"``
            enables the purge above; anything else, including ``None``,
            skips it).
        embedding_model: Embedding model name passed through to the vector
            backend purge call, matching the model the live index was
            built with (see :class:`athenaeum.search.VectorBackend`).
        registry: Dimension registry (issue athenaeum#716) used to decide
            which separator dimensions a fold widens / narrowing-checks.
            Defaults to :data:`athenaeum.dimensions.DEFAULT_REGISTRY` (the
            kernel-only registry), matching
            :func:`athenaeum.comparator.compare_pages`'s own default.

    Returns:
        ``{"ok": bool, "error_code": str | None, "message": str,
           "resolved_block": str | None}``. A ``fold-into-existing``
        approve additionally sets ``"folded_sources"`` (the tombstoned
        source paths), ``"aliases_added"`` (the new alias slugs recorded),
        and ``"links_rewritten"`` (the count of sibling wiki files whose
        inbound wikilinks were repointed).
    """
    wiki_path = store.directory("wiki", location=location)
    if decision not in ("approve", "reject", "attach-as-subpage"):
        return {
            "ok": False,
            "error_code": "invalid_decision",
            "message": (
                "decision must be 'approve', 'reject' or 'attach-as-subpage', "
                f"got {decision!r}"
            ),
            "resolved_block": None,
        }
    if not file_present(merges_path):
        return {
            "ok": False,
            "error_code": "file_missing",
            "message": f"pending merges file not found: {merges_path}",
            "resolved_block": None,
        }
    text, merges_version = read_text_versioned(merges_path)
    if text is None:
        return {
            "ok": False,
            "error_code": "file_missing",
            "message": f"pending merges file not found: {merges_path}",
            "resolved_block": None,
        }
    blocks = split_merge_blocks(text)
    if not blocks:
        return {
            "ok": False,
            "error_code": "id_not_found",
            "message": "no pending merge blocks in file",
            "resolved_block": None,
        }

    target_pm: PendingMerge | None = None
    resolved_text: str | None = None
    target_index: int | None = None
    rewritten: list[str] = []
    for block_text in blocks:
        pm = parse_merge_block(block_text)
        if pm is None or pm.id != merge_id:
            rewritten.append(block_text)
            continue
        if pm.resolved:
            return {
                "ok": False,
                "error_code": "already_resolved",
                "message": f"merge {merge_id} already resolved",
                "resolved_block": None,
            }
        target_pm = pm
        resolved_text = _rewrite_block_resolved(
            block_text,
            decision,
            note,
            auto_applied=auto_applied and decision == "approve",
            answered_at=answered_at,
        )
        target_index = len(rewritten)
        rewritten.append(resolved_text)

    if target_pm is None:
        return {
            "ok": False,
            "error_code": "id_not_found",
            "message": f"merge id not found: {merge_id}",
            "resolved_block": None,
        }

    # A source no file system can name is never read. Refused, except that a
    # rejection still closes the proposal and is recorded between the others.
    nameable = [s for s in target_pm.sources if _usable_name(s, wiki_path)]
    unusable = next((s for s in target_pm.sources if s not in nameable), None)
    if unusable is not None and decision != "reject":
        return {
            "ok": False,
            "error_code": "source_unusable",
            "message": (
                f"{unusable!r} does not name a file, so the proposal cannot be "
                "applied. Nothing was written; reject it to close it."
            ),
            "resolved_block": None,
        }

    # A question acts only on files of its own store. Refused before any write.
    may_act = storage.own_files(store)
    recordable: list[str] = []
    for src in nameable:
        named = Path(src).expanduser()
        places = [named if named.is_absolute() else wiki_path / named, named]
        present = [p for p in places if file_present(p)]
        for p in present:
            storage.pin_checked(p)
        if not all(may_act(p) for p in present):
            # With an unusable source the rejection must still be able to close
            # the proposal, so such a file is only left out of the record.
            if unusable is not None:
                continue
            return {
                "ok": False,
                "error_code": "source_outside_store",
                "message": (
                    f"{src} is not a file a question may change. Nothing was written."
                ),
                "resolved_block": None,
            }
        recordable.append(src)

    if decision == "approve" and (auto_applied or not by_person):
        from athenaeum.triage_settled import ERROR_HELD, HELD_MESSAGE, held_by

        touched = [
            *(resolve_source_path(s, store=store, location=location) for s in nameable),
            resolve_target_page(target_pm.merge_target_name, store, location=location),
        ]
        if undone := undone_between_pages(wiki_path, touched):  # athenaeum#4462
            return {
                "ok": False,
                "error_code": ERROR_UNDONE_BEFORE,
                "message": f"{UNDONE_BEFORE_MESSAGE} ({', '.join(undone)})",
                "resolved_block": None,
            }
        if held := held_by(touched, apart_from=merge_id):
            return {
                "ok": False,
                "error_code": ERROR_HELD,
                "message": f"{HELD_MESSAGE} ({held})",
                "resolved_block": None,
            }

    # athenaeum#2619: a merge (or attach) never crosses a surface. Refused before
    # any write, checkbox unflipped, as a named error code.
    if decision in ("approve", "attach-as-subpage"):
        _guard_root = wiki_path
        _guard_locator = locator_for(store, location=location)
        if _guard_locator.surfaces:
            _guard_pages = [
                p
                for p in (
                    resolve_source_path(src, store=store, location=location)
                    for src in target_pm.sources
                )
                if p is not None
            ]
            _guard_target = resolve_target_page(
                target_pm.merge_target_name, store, location=location
            )
            # A target no page owns would be CREATED under wiki/: fail closed
            # when that would pull surface pages into the wiki surface.
            _guard_pages.append(
                _guard_target
                if _guard_target is not None
                else _guard_root / f"{slugify(target_pm.merge_target_name)}.md"
            )
            try:
                assert_same_surface(_guard_locator, _guard_pages)
            except CrossStoreMergeError as exc:
                return {
                    "ok": False,
                    "error_code": CROSS_STORE_MERGE_ERROR_CODE,
                    "message": str(exc),
                    "resolved_block": None,
                }

    warning: str | None = None
    extra_response: dict = {}
    # Issue athenaeum#716: the fold-specific ledger keys (`folded_sources`,
    # `aliases_added`, `links_rewritten` detail, `canonical_content_hash`,
    # `coordinates_widened`), forwarded to `record_merge_provenance` below.
    # Stays empty for `create-merged` and for `reject`, so neither write a
    # single one of these fold-only keys onto their ledger record.
    fold_ledger_extra: dict[str, Any] = {}
    # Issue athenaeum#2184: (absorbed_uid, canonical_uid) pairs a fold absorbed.
    contact_fold_pairs: list[tuple[str, str]] = []
    contact_fold_types: dict[str, str] = {}

    storage.refuse_if_any_moved()  # before the first write, so none is half done

    # Apply the side-effect tied to the decision BEFORE flushing the file.
    if decision == "approve":
        root = wiki_path
        storage.dir_view(root).ensure_dir()
        target_slug = slugify(target_pm.merge_target_name)
        # Issue athenaeum#1642: resolve the target by IDENTITY, through the
        # same :func:`resolve_target_page` the proposal-time
        # :func:`athenaeum.pending_merges.classify_write_kind` uses — never by filename shape alone.
        # A real corpus page lives at ``<uid>-<slug>.md``, so the old
        # ``root / f"{target_slug}.md"`` derivation found nothing for it:
        # the proposal classified ``create-merged`` and this branch then
        # wrote a duplicate page rather than folding. Sharing the resolver
        # is what makes the docstring invariant on ``classify_write_kind``
        # structural — a ``fold-into-existing`` proposal cannot later fail
        # ``fold_target_missing``, and a ``create-merged`` one cannot later
        # fail ``target_exists``, because both questions are now answered by
        # the same function over the same corpus.
        resolved_target = resolve_target_page(
            target_pm.merge_target_name, store, location=location
        )
        # ``None`` means no page owns the slug: the create path writes the
        # new page at the bare-slug filename, exactly as before.
        target_path = (
            resolved_target
            if resolved_target is not None
            else root / f"{target_slug}.md"
        )
        write_kind = target_pm.write_kind

        # Issue athenaeum#2621: refuse BEFORE any mutation when the target or
        # any source page lives on a read-only surface.
        _ro_block = _read_only_preflight(
            [target_path, *target_pm.sources],
            root,
            op=f"merge ({write_kind})",
            store=store,
            location=location,
        )
        if _ro_block is not None:
            return _ro_block

        # Issue athenaeum#4043: a proposal queued before the source-collision
        # fix can resolve to one of its own sources (the one that sorts first)
        # instead of its canonical page. Refuse before any mutation, and leave
        # the block open, rather than tombstone the canonical page.
        if (
            write_kind == "fold-into-existing"
            and resolved_target is not None
            and _fold_target_is_noncanonical_source(
                target_pm.merge_target_name,
                target_pm.sources,
                resolved_target,
                store,
                Path(root),
                location=location,
            )
        ):
            return {
                "ok": False,
                "error_code": "fold_target_is_source",
                "message": (
                    f"fold target {target_pm.merge_target_name!r} resolves to "
                    f"{resolved_target.name}, which is one of this proposal's "
                    f"sources, not its canonical page {Path(target_pm.sources[0]).name}; "
                    "more than one source owns that slug, so the target was "
                    "picked by sort order. Refusing to fold. Reject this "
                    "proposal and propose the fold again (athenaeum decisions "
                    "propose-fold keys it on the canonical page's filename stem)."
                ),
                "resolved_block": None,
            }

        if write_kind == "fold-into-existing":
            # Issue athenaeum#748: re-verify the fold target actually exists
            # before taking the delete-sources path. ``write_pending_merge``
            # now derives ``write_kind`` and cannot produce a fold block for a
            # non-existent target, but a hand-edited / legacy sidecar block can
            # still carry a misclassified ``fold-into-existing``. Folding when
            # the target is absent would write the draft to a NEW page and then
            # delete every source — including the canonical page the fold was
            # meant to fold INTO (the 2026-08-02 incident). Fail closed with a
            # distinct error code instead of proceeding to the delete; do NOT
            # flip the checkbox (return before flushing ``rewritten``).
            if resolved_target is None:
                return {
                    "ok": False,
                    "error_code": "fold_target_missing",
                    "message": (
                        f"fold target {target_path} does not exist; refusing "
                        "to fold — a fold whose target is absent would delete "
                        "the source pages and create a new page. Reclassify "
                        "as create-merged (rename merge_target_name to the "
                        "canonical page's name)."
                    ),
                    "resolved_block": None,
                }
            from athenaeum.merge_drop_guard import drop_refusal

            _fold_sources = [
                str(resolve_source_path(s, store=store, location=location) or s)
                for s in target_pm.sources
            ]
            if refusal := _label_refusal(store, _fold_sources, resolved_target):
                return refusal
            target_pm = _with_pointers(_fold_sources, resolved_target, target_pm)
            # Issue athenaeum#4152: no writer's draft drops a value unasked.
            if refusal := drop_refusal(
                target_pm, str(resolved_target), _fold_sources, accept_loss=accept_loss
            ):
                return refusal
            if refusal := _unreadable_contacts_refusal(store, _fold_sources, resolved_target):
                return refusal
            # Issue athenaeum#947 once refused this fold with ``no_git_repo`` on a store
            # with no git history. athenaeum#3790 replaced that gate: every page the
            # fold replaces (the canonical page, each tombstoned source, each
            # link-rewritten sibling) has its pre-image filed in the shared undo area by
            # the storage layer, on every medium. With git, the provenance snapshot and
            # the fold commit below are still made; without it the wiki root scopes the
            # fold and no commit is made.
            repo_root = _find_git_repo(store, location=location) or Path(root)
            # Issue athenaeum#2184: the canonical's uid, read BEFORE the fold
            # rewrites the page, so the absorbed uids' contact records can be
            # folded onto it afterwards.
            try:
                canonical_meta, _ = parse_frontmatter(
                    read_file_text(target_path)
                )
            except READ_ERRORS:
                canonical_meta = {}
            canonical_uid_for_contacts = str(
                (canonical_meta or {}).get("uid", "") or ""
            ).strip()
            # athenaeum#4361: the kept page takes on values that nobody has confirmed.
            if refusal := _hold_refusal(store, _fold_sources, target_path, target_pm):
                return refusal
            shown = [
                (Path(p).name, storage.read_file(Path(p)) or b"")
                for p in (target_path, *_fold_sources)
            ]
            # One undo copy per page the fold replaces.
            with storage.undo_operation(), storage.shown_openly(*shown):
                fold_result = _apply_fold_into_existing(
                    target_pm,
                    target_path=target_path,
                    target_slug=target_slug,
                    store=store,
                    location=location,
                    repo_root=repo_root,
                    cache_dir=cache_dir,
                    search_backend=search_backend,
                    embedding_model=embedding_model,
                    registry=registry,
                    rejection_cooldown_lapsed=rejection_cooldown_lapsed,
                    # Issue athenaeum#2076: the athenaeum#2069 widen path (universal
                    # marker / fold_widen_impossible decision) now applies to
                    # any proposal a HUMAN has approved, regardless of origin
                    # (name-collision scan, qualified-name scan athenaeum#1577,
                    # wiki-dedupe cluster, manual propose-fold) — never to a
                    # non-human auto-apply (`auto_applied=True`: T2
                    # auto-finalize athenaeum#602, unambiguous-collision
                    # auto-merge athenaeum#1170, fold-on-duplicate reversible-
                    # verdict auto-apply), which keeps the pre-existing hard
                    # narrowing refusal.
                    human_approved=not auto_applied,
                )
            if not fold_result["ok"]:
                if fold_result["error_code"] == "fold_source_already_tombstoned":
                    # Issue athenaeum#2072: this refusal is PERMANENT, unlike
                    # fold_target_missing/no_git_repo (transient/fixable by
                    # a human) — a tombstone's folded_into is set once and
                    # never re-pointed, so retrying on every future tick
                    # can never succeed. Archive the block now (never
                    # delete), note the outcome on the provenance ledger,
                    # and still report ok=False/unapplied — the fold did
                    # NOT run, so no caller may count this as a successful
                    # merge.
                    assert target_index is not None  # set wherever target_pm is
                    remaining_blocks = [
                        b for i, b in enumerate(rewritten) if i != target_index
                    ]
                    archive_reason = (
                        f"fold_source_already_tombstoned: {fold_result['message']}"
                    )
                    archive_stale_merge_block(
                        merges_path,
                        target_pm.raw_block,
                        store=store,
                        location=location,
                        remaining_blocks=remaining_blocks,
                        reason=archive_reason,
                    )
                    record_merge_provenance(
                        root,
                        merge_id=target_pm.id,
                        write_kind=write_kind,
                        # Issue athenaeum#2545: match the ledger's
                        # ``canonical_slug`` to the value `folded_into` is
                        # now stamped with (``target_path.stem``), so a
                        # later `find_fold_record` lookup by identity still
                        # finds this record.
                        canonical_slug=target_path.stem,
                        source_paths=list(target_pm.sources),
                        auto_applied=False,
                        applied=False,
                        error_code=fold_result["error_code"],
                    )
                    return {
                        "ok": False,
                        "error_code": fold_result["error_code"],
                        "message": fold_result["message"],
                        "resolved_block": None,
                        "archived": True,
                    }
                return {
                    "ok": False,
                    "error_code": fold_result["error_code"],
                    "message": fold_result["message"],
                    "resolved_block": None,
                    # Issue athenaeum#2076 (AC2): per-skip detail for
                    # `fold_narrows_coordinate` / `fold_widen_impossible` —
                    # present only on those two error codes, ``None``
                    # otherwise, never a guess.
                    "proposal_id": fold_result.get("proposal_id"),
                    "dimension": fold_result.get("dimension"),
                    "value_a": fold_result.get("value_a"),
                    "value_b": fold_result.get("value_b"),
                }
            extra_response = {
                "folded_sources": fold_result["folded_sources"],
                "aliases_added": fold_result["aliases_added"],
                "links_rewritten": fold_result["links_rewritten"],
            }
            # A tombstone keeps its frontmatter, so each folded source's uid
            # is still readable after the fold.
            page_uids: list[dict[str, str]] = []
            if canonical_uid_for_contacts:
                page_uids.append({"page": target_path.stem, "uid": canonical_uid_for_contacts})
            for folded in fold_result["folded_sources"]:
                try:
                    folded_meta, _ = parse_frontmatter(read_file_text(Path(folded)))
                except READ_ERRORS:
                    continue
                absorbed_uid = str((folded_meta or {}).get("uid", "") or "").strip()
                if absorbed_uid:
                    page_uids.append({"page": Path(folded).stem, "uid": absorbed_uid})
                if (
                    canonical_uid_for_contacts
                    and absorbed_uid
                    and absorbed_uid != canonical_uid_for_contacts
                ):
                    contact_fold_pairs.append((absorbed_uid, canonical_uid_for_contacts))

                    contact_fold_types[absorbed_uid] = resolve_page_type(folded_meta or {})
            fold_ledger_extra = {
                "folded_sources": fold_result["folded_sources"],
                "aliases_added": fold_result["aliases_added"],
                "links_rewritten": fold_result["link_details"],
                "canonical_content_hash": fold_result["canonical_content_hash"],
                "canonical_aliases": fold_result["canonical_aliases"],
                "canonical_pre_fold_undo": fold_result["canonical_pre_fold_undo"],
                "canonical_text_sha256": fold_result["canonical_text_sha256"],
                "coordinates_widened": fold_result["coordinates_widened"],
                "widen_answers": fold_result["widen_answers"],
                "coordinates_kept": fold_result["coordinates_kept"],
                "page_uids": page_uids,
            }
        else:
            # ``create-merged`` path — UNCHANGED behavior. A misclassified
            # create-kind proposal that hits an existing slug still fails
            # closed here (defense in depth): the athenaeum#421 precheck should have
            # classified it fold-into-existing, but a stale/hand-edited
            # block's write_kind is not trusted blindly.
            if resolved_target is not None:
                # Fail closed: do NOT flip the checkbox; the human must
                # rename the merge_target_name or resolve the existing
                # wiki entry.
                return {
                    "ok": False,
                    "error_code": "target_exists",
                    "message": (
                        f"{target_path} already exists; rename merge_target_name "
                        "or resolve the existing memory first"
                    ),
                    "resolved_block": None,
                }
            _sources = [
                str(resolve_source_path(s, store=store, location=location) or s)
                for s in target_pm.sources
            ]
            if refusal := _label_refusal(store, _sources, target_path):
                return refusal
            target_pm = _with_pointers(_sources, target_path, target_pm)
            if _sources:  # athenaeum#4490: the new page is no looser than its sources
                target_pm = replace(
                    target_pm,
                    draft_merged_body=label_as(
                        target_pm.draft_merged_body,
                        Path(_sources[0]),
                        label_rule(storage.root_config(store)),
                    ),
                )
            if refusal := _hold_refusal(store, _sources, target_path, target_pm):
                return refusal
            if refusal := _private_page_refusal(store, target_pm, location):
                return refusal
            draft_meta, _ = parse_frontmatter(target_pm.draft_merged_body)
            page_id = str((draft_meta or {}).get("uid") or "").strip() or target_pm.id
            try:
                of_page = public_name(
                    target_pm.merge_target_name,
                    page_id=page_id,
                    store=store,
                    config=storage.store_config(store),
                    page_type=resolve_page_type(draft_meta or {}) or None,
                    location=location,
                )
                draft, cut = _with_public_name(
                    target_pm.draft_merged_body,
                    "",
                    page_id=page_id,
                    store=store,
                    location=location,
                )
            except UndecidedText as exc:
                return _held_refusal(exc)
            if of_page.count:
                target_path = root / f"{slugify(of_page.name)}.md"
            if of_page.count or cut:
                extra_response = {"name_shortened": target_path.stem}
            _refs, _target = _carry_to_merged_page(
                store, _sources, target_path, target_pm, location=location
            )
            try:
                write_text(target_path, draft, expect=None)
            except storage.HeldPublicWrite as exc:
                return _held_refusal(exc)
            except ConflictError:
                # The page appeared since the check above: same refusal, nothing
                # was overwritten.
                return {
                    "ok": False,
                    "error_code": "target_exists",
                    "message": (
                        f"{target_path} already exists; rename merge_target_name "
                        "or resolve the existing memory first"
                    ),
                    "resolved_block": None,
                }
            storage.carry_put_back(store, _refs, _target, draft)

        record_merge_provenance(
            root,
            merge_id=target_pm.id,
            write_kind=write_kind,
            # Issue athenaeum#2545: ``target_path.stem`` — identical to
            # ``target_slug`` for a bare-slug target (``create-merged``
            # always writes one), and the canonical's real filename stem
            # for ``fold-into-existing``, matching the tombstone's
            # ``folded_into`` value so `find_fold_record` keeps resolving.
            canonical_slug=target_path.stem,
            source_paths=list(target_pm.sources),
            auto_applied=auto_applied,
            **fold_ledger_extra,
        )
        if contact_fold_pairs:
            # Issue athenaeum#2184: fold each absorbed uid's excluded contact
            # record onto the canonical's. Best-effort — never fails the merge,
            # whose page writes have already landed. The excluded surface is
            # not in the recall index, so nothing here rebuilds it.
            from athenaeum.contact_record_fold import fold_contact_records_after_merge

            # The records fold against *store* as the knowledge root (athenaeum#3919).
            contact_fold = fold_contact_records_after_merge(
                store,
                contact_fold_pairs,
                absorbed_page_types=contact_fold_types,
            )
            if contact_fold.records_folded:
                extra_response["contact_records_folded"] = contact_fold.records_folded
                # So that an unfold misses them when the private folder is away.
                record_merge_provenance(
                    root,
                    merge_id=target_pm.id,
                    write_kind=WRITE_KIND_CONTACTS,
                    canonical_slug=target_path.stem,
                    source_paths=[],
                    page_uids=[e for e in page_uids if e["uid"] in contact_fold_types],
                )
            if contact_fold.errors:
                extra_response["contact_records_not_folded"] = contact_fold.errors
    elif decision == "attach-as-subpage":
        # Issue athenaeum#2539: attach the proposal's other source page as a
        # sub-page of its target, instead of merging or rejecting. Folds
        # nothing and writes no tombstone — the two pages stay exactly as
        # they are, linked by the first-class parent/child relation
        # (athenaeum#2535) rather than one of them being absorbed.
        root = wiki_path
        resolved_target = resolve_target_page(
            target_pm.merge_target_name, store, location=location
        )
        _ro_block = _read_only_preflight(
            [p for p in (resolved_target, *target_pm.sources) if p],
            root,
            op="attach-as-subpage",
            store=store,
            location=location,
        )
        if _ro_block is not None:
            return _ro_block
        if resolved_target is None:
            return {
                "ok": False,
                "error_code": "attach_target_missing",
                "message": (
                    f"no existing page resolves to {target_pm.merge_target_name!r}; "
                    "attach-as-subpage requires an existing target page to "
                    "attach the other source under"
                ),
                "resolved_block": None,
            }
        other_sources = [
            s for s in target_pm.sources if resolved_path(Path(s)) != resolved_path(resolved_target)
        ]
        if len(other_sources) != 1:
            return {
                "ok": False,
                "error_code": "attach_source_ambiguous",
                "message": (
                    "attach-as-subpage needs exactly one source distinct from "
                    f"the target; got {len(other_sources)} (sources: "
                    f"{target_pm.sources!r})"
                ),
                "resolved_block": None,
            }
        child_path = Path(other_sources[0])
        try:
            child_meta, _ = parse_frontmatter(read_file_text(child_path))
        except (OSError, UnicodeDecodeError) as exc:
            return {
                "ok": False,
                "error_code": "attach_source_unreadable",
                "message": f"could not read source page {child_path}: {exc}",
                "resolved_block": None,
            }
        try:
            target_meta, _ = parse_frontmatter(read_file_text(resolved_target))
        except (OSError, UnicodeDecodeError) as exc:
            return {
                "ok": False,
                "error_code": "attach_target_unreadable",
                "message": f"could not read target page {resolved_target}: {exc}",
                "resolved_block": None,
            }
        child_uid = str((child_meta or {}).get("uid", "") or "").strip()
        target_uid = str((target_meta or {}).get("uid", "") or "").strip()
        if not child_uid or not target_uid:
            return {
                "ok": False,
                "error_code": "attach_uid_missing",
                "message": (
                    f"{'source' if not child_uid else 'target'} page has no "
                    "uid: frontmatter; cannot set a relation"
                ),
                "resolved_block": None,
            }
        try:
            # Deliberately via="fold", not via="attach" — see this function's
            # own docstring and athenaeum#2538 for why the distinction matters.
            set_relation(
                store,
                child_uid=child_uid,
                parent_uid=target_uid,
                via="fold",
                location=location,
            )
        except RelationError as exc:
            return {
                "ok": False,
                "error_code": "attach_relation_refused",
                "message": str(exc),
                "resolved_block": None,
            }
        record_merge_provenance(
            root,
            merge_id=target_pm.id,
            write_kind="attach-as-subpage",
            canonical_slug=resolved_target.stem,
            source_paths=list(target_pm.sources),
            auto_applied=auto_applied,
        )
    elif decision == "reject" and len(recordable) >= 2:
        # Issue athenaeum#715 (restating athenaeum#658's D3): a rejection means "these
        # two are NOT the same claim" — a completely different assertion
        # from "A refines B", so it must never be recorded as a
        # fabricated `refines:` declaration. Instead write an honest,
        # non-directional `merge_rejected_with:` record into the first
        # source memory naming the second.
        # `athenaeum.declared_relationships.declared_relationship` reads
        # this field and returns the distinct `"declared-merge-rejection"`
        # rationale, which keeps
        # Lane 1 / athenaeum#167's declared-pair short-circuit suppressing this
        # pair on future detector runs with NO config gate — deleting the
        # marker outright without a replacement would make every rejected
        # pair re-propose on every nightly run, which the issue's
        # Definition of Done forbids.
        #
        # Deliberately NOT plumbed into the verdict ledger here:
        # `verdicts.append_verdict` requires a `RunLock` that
        # `resolve_merge` does not hold, and this module has no ledger
        # integration at all today. Writing a `distinct` verdict from this
        # path is a materially larger change than this fix and properly
        # belongs to the comparator's own `athenaeum decisions recompare`
        # command, which already exists — do not re-derive this boundary
        # in a future pass without re-reading this comment.
        #
        # Migration note: existing corpus pages may already carry
        # fabricated `refines:` edges from rejections recorded before this
        # change. This stops NEW ones; it does not rewrite any existing
        # store (out of scope here).
        src_a = Path(recordable[0])
        src_b = Path(recordable[1])

        def _frontmatter_name_or_stem(path: Path) -> str:
            """Prefer the page's own frontmatter ``name:`` so renames /
            custom slugs round-trip; fall back to the filename stem (minus
            a conventional raw-intake prefix) only when the frontmatter is
            missing/unreadable."""
            if is_file(path):
                try:
                    text = read_file_text(path)
                    meta, _ = parse_frontmatter(text)
                    if isinstance(meta, dict):
                        raw_name = meta.get("name")
                        if isinstance(raw_name, str) and raw_name.strip():
                            return raw_name.strip()
                except READ_ERRORS:
                    pass
            stem = path.stem
            for prefix in ("feedback_", "project_", "reference_", "user_", "recall_"):
                if stem.startswith(prefix):
                    return stem[len(prefix) :]
            return stem

        other_name = _frontmatter_name_or_stem(src_b)
        self_name = _frontmatter_name_or_stem(src_a)
        warnings: list[str] = []
        # Issue athenaeum#2546 AC1: write the honest, non-directional
        # declaration onto BOTH sources, each naming the other — not only
        # source A as athenaeum#715 originally did. `declared_relationship`
        # already suppressed the pair from either side carrying the link
        # alone, but a fold-carry (`_apply_fold_write` below) only reads the
        # SURVIVING side's own frontmatter, so whichever of A/B later gets
        # folded away must have carried its own copy for the other's link
        # to be there to carry forward.
        if not is_file(src_a):
            warnings.append(
                "merge_rejection_write_failed: source A unavailable or unwritable; "
                "merge will re-propose on next run"
            )
        else:
            try:
                _add_merge_rejection_declaration(
                    src_a, other_name, wiki_path
                )
            except OSError:
                warnings.append(
                    "merge_rejection_write_failed: source A unavailable or "
                    "unwritable; merge will re-propose on next run"
                )
        if not is_file(src_b):
            warnings.append(
                "merge_rejection_write_failed: source B unavailable or unwritable; "
                "merge will re-propose on next run"
            )
        else:
            try:
                _add_merge_rejection_declaration(
                    src_b, self_name, wiki_path
                )
            except OSError:
                warnings.append(
                    "merge_rejection_write_failed: source B unavailable or "
                    "unwritable; merge will re-propose on next run"
                )
        if warnings:
            warning = "; ".join(warnings)

    primary_parts = ["# Pending Merges", *rewritten]
    primary_body = "\n\n---\n\n".join(primary_parts) + "\n"

    def _replan_flush(current: str) -> str | None:
        # The queue changed since it was read, after the decision's side effects
        # ran: flip the checkbox on the block as it is now, keeping what the other
        # writer did. A block resolved or removed meanwhile has nothing left to flip.
        nonlocal resolved_text
        fresh: list[str] = []
        flipped_text: str | None = None
        for fresh_block in split_merge_blocks(current):
            fresh_pm = parse_merge_block(fresh_block)
            if fresh_pm is None or fresh_pm.id != merge_id or fresh_pm.resolved:
                fresh.append(fresh_block)
                continue
            flipped_text = _rewrite_block_resolved(
                fresh_block,
                decision,
                note,
                auto_applied=auto_applied and decision == "approve",
                answered_at=answered_at,
            )
            fresh.append(flipped_text)
        if flipped_text is None:
            log.warning(
                "pending_merges: merge %s was resolved or removed by another writer "
                "while it was being applied; the queue is left as that writer wrote it",
                merge_id,
            )
            return None
        resolved_text = flipped_text
        return "\n\n---\n\n".join(["# Pending Merges", *fresh]) + "\n"

    write_or_replan(merges_path, primary_body, merges_version, _replan_flush)

    response: dict = {
        "ok": True,
        "error_code": None,
        "message": "ok",
        "resolved_block": resolved_text,
    }
    response.update(extra_response)
    if warning is not None:
        response["warning"] = warning
    return response
