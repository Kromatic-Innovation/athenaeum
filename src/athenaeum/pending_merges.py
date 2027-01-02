# SPDX-License-Identifier: Apache-2.0
"""Pending-merge proposal sidecar (issue athenaeum#169, Lane 3) — records (tier 4).

Contract: owns the ``wiki/_pending_merges.md`` sidecar file end to end —
its block format, parsing, writing (with idempotent id-based dedup),
archiving, and revalidation/retirement of stale queued proposals. Mirrors
the ``_pending_questions.md`` sidecar but for resolver-proposed memory
merges. When the resolver returns ``action="propose_merge"``, the
proposal is appended to ``wiki/_pending_merges.md`` for human approval —
NOT auto-applied.

Factoring rule: this module owns the SIDECAR FILE FORMAT AND STORAGE only
— it does not decide WHETHER a merge should be proposed (that judgment
lives in ``merge.py`` / ``wiki_dedupe.py`` / the resolver) and it does not
decide whether a QUEUED proposal is still valid under today's gates beyond
what ``revalidate_pending_merges`` can prove from the stored block alone
(see that function's own docstring for the narrow, deliberately-incomplete
gate set it re-checks).

SCC membership. This module is imported at top level by
``merge.py`` (``write_pending_merge``), ``wiki_dedupe.py``, and ``librarian.py``
(all normal downward dependencies from their side). The librarian-centered
named-8 coupling was dissolved in issue athenaeum#545; this module's OWN cycle with
``merge`` (it hinged on ``_merge_proposal_suppression_reason``, not one of
athenaeum#545's three hoisted primitives) survived as a PRE-EXISTING residual SCC
``{merge, pending_merges, calibration, reasoning_tiers}`` and was dissolved in
issue athenaeum#640:

- ``revalidate_pending_merges`` formerly took a deferred ``from athenaeum.merge
  import _merge_proposal_suppression_reason`` because ``merge.py`` imports
  ``write_pending_merge`` FROM this module at top level, so a module-level import
  of ``merge`` would have been circular. Issue athenaeum#640 hoisted that guardrail DOWN
  to the :mod:`athenaeum.merge_type_gate` leaf, so this module now imports it at
  top level like any other downward dependency and the cycle is gone.

Block format (mirrors ``_pending_questions.md``):

::

    ## [YYYY-MM-DD] Merge: "<merge-target-name>"
    - [ ] Approve this merge? Sources: <path-a>, <path-b>
    **Rationale**: <one sentence>
    **Sources**:
    - <absolute path to source memory a>
    - <absolute path to source memory b>
    **Confidence**: 0.92
    **Draft**:
    ```markdown
    <draft_merged_body>
    ```

The human approves by:

1. Flipping ``- [ ]`` to ``- [x]`` and calling
   :func:`athenaeum.merge_resolution.resolve_merge` ("approve") via the MCP tool, OR
2. Calling :func:`athenaeum.merge_resolution.resolve_merge` ("reject") with a note. Rejection
   writes a ``refines:`` declaration into one source file so the
   detector's declared-relationship short-circuit stops re-flagging
   the pair (see :mod:`athenaeum.merge` Lane 1 / athenaeum#167).

On the next ``athenaeum ingest-answers`` run (or a dedicated
``ingest-merges`` invocation), approved/rejected blocks are moved to
``_pending_merges_archive.md``.

Nested fences in a Draft body
------------------------------

A Draft body is written between a ```` ```markdown ```` opener and a
bare ```` ``` ```` closer (three backticks). If the draft content itself
needs a fenced snippet (e.g. documenting a shell command), that inner
fence MUST use a different backtick-run length than three — four
backticks (` ```` `) by convention — so it cannot be mistaken for the
outer fence's closer. See :func:`_scan_fence_state` (athenaeum#292).
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import logging
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Literal, cast

from athenaeum import queue_file, storage
from athenaeum.answers import (
    engine_text,
    parse_pending_questions,
    resolve_by_id,
)
from athenaeum.clock import now_iso
from athenaeum.declared_relationships import (
    DeclaredRelationshipFacts,
    merge_rejection_conflict,
)
from athenaeum.merge_type_gate import _merge_proposal_suppression_reason
from athenaeum.models import (
    aliases_of,
    is_tombstone,
    parse_frontmatter,
    render_frontmatter,
    slugify,
    tombstone_target,
)
from athenaeum.pass_memo import kept, latest, reading
from athenaeum.sidecar_blocks import (
    MARKDOWN_FENCE_OPEN_RE,
    escape_block_text,
    escape_draft_text,
    one_line,
    scan_fence_state,
    split_blocks,
)
from athenaeum.storage import (
    ANY,
    BackendKeyError,
    ConflictError,
    local,
)
from athenaeum.store_boundary import (
    extra_roots_once,
    extra_surface_roots,
)
from athenaeum.tombstone_sources import sources_are_settled, tombstoned_sources
from athenaeum.undone_folds import was_undone

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Storage seam (storage epic athenaeum#3221, wave lane wb04-pending-merges)
# ---------------------------------------------------------------------------
#
# Every file a path names in this module is reached through
# :func:`athenaeum.storage.dir_view` (queue sidecars and wiki pages alike) or the
# repository handle, never by a direct file or process call. The helpers keep the
# direct calls' shapes (text in, text out, ``FileNotFoundError`` for a missing file)
# so the call sites read as they did.

#: Errors a read through the seam raises where ``Path.read_text`` raised ``OSError``.
READ_ERRORS = (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError)

#: Attempts a compare-and-swap rewrite makes (each re-plans against a fresh read)
#: before the conflict is raised to the caller.
_CAS_ATTEMPTS = 5


def _universal_newlines(text: str) -> str:
    """Text mode's newline translation (``\\r\\n`` and ``\\r`` become ``\\n``)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def file_door(path: Path) -> tuple[Any, str]:
    """``(door, name)`` for the file at *path*: ``pages`` for a page, else ``files``."""
    target = Path(path)
    view = storage.dir_view(target.parent)
    name = target.name
    if name.endswith(".md") and not name.startswith(("_", ".")):
        return view.pages, name
    return view.files, name


def read_text_versioned(path: Path) -> tuple[str | None, str | None]:
    """``(text, version)`` of the file at *path*; ``(None, None)`` when there is none.

    The version is taken before the bytes are read, so a write that passes it as
    ``expect=`` never replaces a file that changed in between.
    """
    queue_file.require(path)
    door, name = file_door(path)
    with queue_file.reading(name):
        meta = door.meta(name)
    if meta is None:
        return None, None
    text = queue_file.read_from(door, name)
    if text is None:
        return None, None
    return _universal_newlines(text), meta.version


def read_file_text(path: Path) -> str:
    """``path.read_text(encoding="utf-8")`` through the seam (``FileNotFoundError`` if absent)."""
    door, name = file_door(path)
    text = queue_file.read_from(door, name)
    if text is None:
        raise FileNotFoundError(2, "No such file or directory", str(path))
    return _universal_newlines(text)


def read_file_bytes(path: Path) -> bytes:
    """``path.read_bytes()`` through the seam (``FileNotFoundError`` if absent)."""
    door, name = file_door(path)
    data = door.read(name)
    if data is None:
        raise FileNotFoundError(2, "No such file or directory", str(path))
    return data


def file_present(path: Path) -> bool:
    """Whether a file exists at *path* (store content: the queue sidecars)."""
    queue_file.refuse_folder(path)
    door, name = file_door(path)
    with queue_file.reading(name):
        return door.meta(name) is not None


def is_file(path: Path) -> bool:
    """Whether *path* is a regular file, following symlinks."""
    return local.probe(path).is_file


def resolved_path(path: Path) -> Path:
    """*path* made absolute with symlinks followed (it need not exist)."""
    return local.probe(path).resolved


def write_text(path: Path, text: str, *, expect: Any = ANY) -> str:
    """Write *text* to *path* atomically and return the new version.

    Replaces only *expect*'s version when one is named. Parents are created.
    """
    door, name = file_door(path)
    storage.refuse_if_moved(path)
    return door.put(name, text.encode("utf-8"), expect=expect)


def cas_rewrite(
    path: Path,
    rewrite: Callable[[str | None], str | None],
    *,
    skip_unreadable: bool = False,
    redact: bool = False,
) -> str | None:
    """Replace the text of *path* with ``rewrite(text)``; ``None`` leaves it alone.

    With *redact* the replace is a redaction (:func:`athenaeum.storage.redact_file`): no
    undo copy keeps the replaced text, and earlier copies of the file are removed
    (athenaeum#3790).

    The write replaces only the version that was read; a file another writer
    changed meanwhile is read again and *rewrite* is applied to that, so a
    concurrent edit is never dropped. Returns the text written (``None`` when
    *rewrite* declined, or, with *skip_unreadable*, when the file could not be
    read). The conflict is raised after :data:`_CAS_ATTEMPTS`.
    """
    for attempt in range(_CAS_ATTEMPTS):
        try:
            text, version = read_text_versioned(path)
        except READ_ERRORS:
            if skip_unreadable:
                return None
            raise
        new = rewrite(text)
        if new is None:
            return None
        try:
            if redact:
                storage.redact_file(path, new.encode("utf-8"), expect=version)
            else:
                write_text(path, new, expect=version)
        except ConflictError:
            if attempt == _CAS_ATTEMPTS - 1:
                raise
            continue
        return new
    raise AssertionError("unreachable")  # pragma: no cover


def write_or_replan(
    path: Path,
    new_text: str,
    version: str | None,
    replan: Callable[[str], str | None],
) -> bool:
    """Write *new_text* over the *version* that was read; re-plan when it lost a race.

    On a conflict the file is read again and ``replan(fresh_text)`` computes the
    edit from it (``None`` declines), so another writer's change is built on, never
    overwritten. Returns whether a write happened.
    """
    try:
        write_text(path, new_text, expect=version)
    except ConflictError:
        pass
    else:
        return True
    return cas_rewrite(path, lambda text: None if text is None else replan(text)) is not None


def strip_draft_bodies(text: str, *, marker: str | None = None) -> tuple[str, int]:
    """*text* with every ``**Draft**:`` field (its fenced body included) removed.

    Returns ``(stripped, count)``. A *marker* line, when given, takes the place of each
    removed field (``athenaeum fold-migrate`` records the undo entry id there).

    The archives are a decision record (athenaeum#3619,
    ``docs/design/undo-window.md``): who decided what, when and why stay, the proposed
    draft body does not. Only a field whose fence opens right after the label and closes
    again is removed; a field whose fence never closes is left whole, so a malformed
    block never loses its trailer. Every other line of the block, the decision and
    ``**Source digest**:`` lines included, is kept byte for byte.
    """
    lines = text.split("\n")
    drop: list[tuple[int, int]] = []
    i = 0
    while i < len(lines):
        if not lines[i].strip().startswith("**Draft**:"):
            i += 1
            continue
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        fence_len = _scan_fence_state(lines[j], 0) if j < len(lines) else 0
        end = None
        if fence_len:
            k = j + 1
            while k < len(lines):
                fence_len = _scan_fence_state(lines[k], fence_len)
                if fence_len == 0:
                    end = k + 1
                    break
                k += 1
        if end is None:
            i += 1
            continue
        drop.append((i, end))
        i = end
    if not drop:
        return text, 0
    kept: list[str] = []
    cursor = 0
    for start, end in drop:
        kept.extend(lines[cursor:start])
        if marker is not None:
            kept.append(marker)
        cursor = end
    kept.extend(lines[cursor:])
    return "\n".join(kept), len(drop)


def _prepend_archived(archive_path: Path, section: str) -> None:
    """Put *section* at the top of the ``# Archived Merges`` file at *archive_path*.

    The proposed draft body is dropped from every block on the way in
    (:func:`strip_draft_bodies`): an archived block is a decision record, and a draft
    is a proposal, not store content (athenaeum#3619). A draft has no store reference
    to copy into the undo area: it was a field of the pending-merges queue file, and
    the pages it proposed to merge keep their own undo copies (the fold's).
    """
    section, _dropped = strip_draft_bodies(section)

    def rewrite(existing: str | None) -> str:
        existing_archive = existing or ""
        if existing_archive.strip():
            if existing_archive.startswith("# Archived Merges"):
                _, _, rest = existing_archive.partition("\n")
                return "# Archived Merges\n\n" + section + "\n\n---\n\n" + rest.lstrip()
            return "# Archived Merges\n\n" + section + "\n\n---\n\n" + existing_archive.lstrip()
        return "# Archived Merges\n\n" + section + "\n"

    cas_rewrite(archive_path, rewrite)


def list_files(view: storage.DirView, *, recursive: bool = True) -> list[Path]:
    """Regular files under *view*'s root as paths, sorted as :meth:`Path.rglob` results sort."""
    root = view.root
    metas = view.files.list("", recursive=recursive)
    return sorted(Path(root) / meta.key.name for meta in metas)


# Header grammar — ``## [ISO-DATE] Merge: "{name}"``.
_HEADER_RE = re.compile(
    r"^## \[(?P<date>[^\]]+)\] Merge: \"" r"(?P<target>(?:[^\"\\]|\\.)*)" r"\"$"
)
CHECKBOX_RE = re.compile(r"^- \[(?P<state>[ xX])\]\s*(?P<question>.*)$")


def _scan_fence_state(line: str, fence_len: int) -> int:
    """Return the updated open-fence backtick-length after ``line``.

    ``fence_len`` is the backtick count of the currently open
    ```markdown fence, or ``0`` when no fence is open. Used identically
    by :func:`split_merge_blocks` and :func:`parse_merge_block` so a Draft body's
    fence boundaries are recognized the same way in both places.

    A fence only closes on a bare-backtick line whose length EXACTLY
    matches the opening fence's length (not CommonMark's "at least as
    many" rule). This lets a Draft body nest its own fenced snippet by
    opening it with a *different* backtick-run length than the
    enclosing ```markdown fence (e.g. a four-backtick inner fence
    inside the three-backtick outer fence) without prematurely closing
    the outer fence — see the module docstring's nested-fence
    convention.

    Delegates to the shared :func:`athenaeum.sidecar_blocks.scan_fence_state`
    (athenaeum#527) with the pending-merges ```markdown fence-opener so the fence state
    machine has exactly one implementation across both sidecars.
    """
    return scan_fence_state(line, fence_len, fence_open_re=MARKDOWN_FENCE_OPEN_RE)


@dataclass
class PendingMerge:
    """Parsed view of one block in ``_pending_merges.md``."""

    id: str
    merge_target_name: str
    sources: list[str]
    rationale: str
    draft_merged_body: str
    confidence: float
    created_at: str
    resolved: bool
    raw_block: str
    decision: Literal["approve", "reject", "attach-as-subpage", ""] = ""
    note: str = ""
    also_affects: list[str] = field(default_factory=list)
    # Issue athenaeum#421: mechanical slug-collision classification recorded at proposal
    # time. ``create-merged`` (slug free) or ``fold-into-existing`` (slug taken
    # by an existing wiki page). Pre-athenaeum#421 blocks lack the line and default to
    # ``create-merged``.
    write_kind: str = "create-merged"
    # Issue athenaeum#602: True iff this block was approved by the T2 auto-finalize
    # path
    # (:func:`athenaeum.merge_resolution.resolve_merge` called with ``auto_applied=True``) rather
    # than by a human. Only ever set on an already-resolved (``approve``)
    # block — see ``_rewrite_block_resolved``'s ``**Auto-applied**:`` line,
    # the human-readable twin of the provenance ledger's ``auto_applied``
    # field (:func:`athenaeum.merge_provenance.build_merge_provenance_record`).
    auto_applied: bool = False
    # Issue athenaeum#1142: which embedder (``athenaeum.clusters.EMBEDDER_*``)
    # produced this cluster's vectors, when the caller supplied one (today,
    # only :mod:`athenaeum.wiki_dedupe`'s write path does). ``""`` for a
    # proposal written without this field — pre-athenaeum#1142 blocks, and any
    # caller (e.g. the raw-intake C3 write path in :mod:`athenaeum.merge`)
    # that does not pass ``embedder=`` to :func:`write_pending_merge` — so a
    # pre-existing block still parses without a KeyError and without
    # fabricating an embedder value nobody recorded.
    embedder: str = ""
    # Issue athenaeum#1990: ISO-8601 UTC resolution timestamp, stamped by
    # :func:`athenaeum.merge_resolution._rewrite_block_resolved` at the moment the checkbox flips —
    # the decision-time metric's resolution-side counterpart to
    # ``created_at``. "" means unresolved, or a resolved block that
    # predates this field.
    answered_at: str = ""
    # Issue athenaeum#1170 code review: the human-readable name to show a
    # reviewer, when it differs from ``merge_target_name`` (which, for a
    # name-collision proposal, is deliberately the canonical page's
    # FILENAME STEM — see :mod:`athenaeum.name_collisions` — so the fold
    # target derivation resolves correctly for an entity-template
    # ``<uid>-<slug>.md`` page, not just a bare-slug one). ``""`` (the
    # default, and every pre-athenaeum#1170 block) means "no override" —
    # :func:`athenaeum.decisions.merge_to_rich` falls back to
    # ``merge_target_name`` in that case, so a caller that never passes
    # this renders and reads byte-identically to before this field existed.
    # Never affects the block's own header title or the fold-target slug
    # derivation — those still use ``merge_target_name`` — this is a pure
    # display override.
    display_name: str = ""
    # athenaeum#4462: the id this merge had when it was made before and undone; ``id`` is
    # derived from it. ``""`` for a merge that was never undone.
    undone_before: str = ""
    # Issue athenaeum#2514 AC2: the ``**Retired**:`` / ``**Archived**:``
    # disposition a queue-hygiene sweep stamps on a block it moves to
    # ``_pending_merges_archive.md`` without any human decision, split into
    # its timestamp and its reason. ``""``/``""`` for every live block and
    # for any block a human actually resolved (that disposition is carried
    # by ``decision``/``answered_at`` instead).
    archived_at: str = ""
    archive_reason: str = ""
    # Issue athenaeum#2514 AC2: the
    # :func:`athenaeum.prior_rulings.source_content_digest` of this
    # proposal's source pages AS THEY WERE when the sweep archived it —
    # what makes "has a source page changed since the archive?" answerable
    # without a clock. ``""`` for a live block and for anything archived
    # before this field existed.
    source_digest: str = ""


WRITE_KINDS = ("create-merged", "fold-into-existing")

#: Rationale prefix :func:`athenaeum.name_collisions.resolve_name_collisions`
#: stamps on every proposal it writes (issue athenaeum#1170). Exported here
#: (name_collisions.py already imports this module, so the constant lives
#: on this side of that one-way edge) so the fold-apply coordinate-widening
#: gate in ``merge_resolution`` (issue athenaeum#2069) can recognize a name-collision-scan
#: proposal without re-deriving the exact string in two places.
NAME_COLLISION_RATIONALE_PREFIX = "athenaeum#1170 nightly name-collision scan"


def identity_slug(path: Path, meta: object) -> str | None:
    """The slug *path* resolves to BY IDENTITY, or ``None``.

    A wiki page identity-resolves to ``slugify(name)`` when its filename is
    either the bare-slug form (``<slug>.md``) or the corpus's real convention,
    ``<uid>-<slug>.md``, where ``<uid>`` is that SAME page's own ``uid:``
    frontmatter (issue athenaeum#1635) — not just any uid-shaped prefix. A
    filename carrying some other prefix (e.g. the ``auto-`` case reported in
    that issue) matches neither form and is deliberately left unresolved:
    widening this to arbitrary prefixes was explicitly out of scope there and
    remains so here.

    This is the SHARED rule (issue athenaeum#1642). It was introduced for
    ``merges propose-fold``'s proposal-time canonical-target check and now
    also backs :func:`find_identity_pages`, so the propose-time check,
    :func:`classify_write_kind` and :func:`athenaeum.merge_resolution.resolve_merge`'s approve-time
    target path cannot drift apart. ``meta`` is typed ``object`` (not
    ``dict``) because it is whatever :func:`athenaeum.models.parse_frontmatter`
    returned, which is not guaranteed to be a mapping for a malformed page.
    """
    p_name = meta.get("name") if isinstance(meta, dict) else None
    if not p_name or not str(p_name).strip():
        return None
    slug = slugify(str(p_name))
    if not slug:
        return None
    if path.name == f"{slug}.md":
        return slug
    p_uid = meta.get("uid") if isinstance(meta, dict) else None
    if p_uid and str(p_uid).strip() and path.name == f"{p_uid}-{slug}.md":
        return slug
    return filename_slug_by_uid(path, meta)


def filename_slug_by_uid(path: Path, meta: object) -> str | None:
    """The slug in ``<uid>-<slug>.md`` when the prefix is the page's own ``uid:``.

    Issue athenaeum#2082: a page renamed in place keeps its ``<uid>-<old-slug>.md``
    filename while its ``name:`` moves on (``81461ddb-alissa.md`` with
    ``name: Alissa Hsu Lynch``). Identity is the uid, not the slug, so a
    filename whose prefix equals the page's own ``uid:`` frontmatter still
    identifies the page, under its FILENAME slug. An arbitrary prefix (the
    ``auto-`` case of athenaeum#1635) never matches: the uid must be the page's
    own. ``None`` when *path* is not of that form or the slug is not already
    in canonical slugified shape.
    """
    p_uid = meta.get("uid") if isinstance(meta, dict) else None
    if not p_uid or not str(p_uid).strip():
        return None
    prefix = f"{p_uid}-"
    if not (path.name.startswith(prefix) and path.name.endswith(".md")):
        return None
    rest = path.name[len(prefix) : -len(".md")]
    if not rest or slugify(rest) != rest:
        return None
    return rest


def _is_tombstone_file(path: Path) -> bool:
    """Whether the page at *path* is a ``status: folded`` tombstone (athenaeum#2082)."""
    try:
        meta, _ = parse_frontmatter(read_file_text(path))
    except READ_ERRORS:
        return False
    return is_tombstone(meta)


def _identity_pages_in_root(
    target_slug: str, root: Path, open_view: Callable[[], storage.DirView], *, recursive: bool
) -> list[Path]:
    """The per-root half of :func:`find_identity_pages` (one surface root).

    *open_view* opens the view over *root*; it is called where the listing is, so a
    refused root is read as a read error exactly as before."""
    found: list[Path] = []
    bare_name = f"{target_slug}.md"
    candidate_pattern = f"*-{target_slug}.md"
    if recursive:
        try:
            listed = list_files(open_view())
        except READ_ERRORS:
            return found
        bare_pages = [p for p in listed if p.name == bare_name]
        candidates = [p for p in listed if fnmatch.fnmatchcase(p.name, candidate_pattern)]
        for bare in bare_pages:
            rel = bare.relative_to(root)
            if (
                not bare.name.startswith("_")
                and not any(p.startswith(".") for p in rel.parts)
                and not _is_tombstone_file(bare)
            ):
                found.append(bare)
    else:
        bare = root / bare_name
        if is_file(bare) and not _is_tombstone_file(bare):
            found.append(bare)
        try:
            candidates = [
                p
                for p in list_files(open_view(), recursive=False)
                if fnmatch.fnmatchcase(p.name, candidate_pattern)
            ]
        except READ_ERRORS:
            candidates = []
    for fpath in candidates:
        if fpath.name.startswith("_"):
            continue
        try:
            f_text = read_file_text(fpath)
        except READ_ERRORS:
            continue
        f_meta, _ = parse_frontmatter(f_text)
        # Issue athenaeum#2082: a tombstone (``status: folded``) is a redirect
        # left by an earlier fold, not a live page — it neither owns the slug
        # nor makes it ambiguous, and can never be a fold target.
        if is_tombstone(f_meta):
            continue
        if identity_slug(fpath, f_meta) == target_slug:
            found.append(fpath)
    return found


def find_identity_pages(
    merge_target_name: str,
    store: storage.StorageFacade,
    *,
    location: str | None = None,
) -> list[Path]:
    """Every live page under the wiki root *store* stands for that owns the slug of
    ``merge_target_name``.

    Ordered: the bare-slug page (``<slug>.md``) first when it exists, then any
    ``<uid>-<slug>.md`` page that identity-resolves to the same slug per
    :func:`identity_slug`, sorted by filename. Usually 0 or 1 entries — a
    second entry means the slug is genuinely ambiguous (both a bare-slug and a
    uid-prefixed page exist for one name, or two uid-prefixed pages share a
    name), which ``merges propose-fold`` refuses at proposal time.

    **A live bare-slug page is matched on filename alone, deliberately**
    (a ``status: folded`` tombstone is skipped, issue athenaeum#2082). That is
    exactly what :func:`classify_write_kind` /
    :func:`athenaeum.merge_resolution.resolve_merge` did before
    issue athenaeum#1642, so every pre-existing corpus shape classifies and
    approves byte-identically; the uid-prefixed form is a pure ADDITION,
    reached only when no bare-slug file owns the slug. Pages whose filename
    starts with ``_`` (``_pending_merges.md`` and friends) are never corpus
    pages and are skipped.

    Cost: one ``exists()`` plus a ``glob("*-<slug>.md")`` whose matches are the
    only files whose frontmatter is read — never a full-corpus scan.
    """
    wiki_root = store.directory("wiki", location=location)
    target_slug = slugify(merge_target_name)
    if not target_slug:
        return []
    found = _identity_pages_in_root(
        target_slug, wiki_root, lambda: storage.dir_view(wiki_root), recursive=False
    )
    # athenaeum#2619: the extra surfaces are part of the same lookup space, so a
    # target that lives on one resolves to its real page (wiki pages first).
    for extra in extra_surface_roots(store, location=location):
        found.extend(
            _identity_pages_in_root(
                target_slug, extra, lambda: storage.dir_view(extra), recursive=True
            )
        )
    return found


def find_fold_target_collisions(
    merge_target_name: str,
    store: storage.StorageFacade,
    *,
    canonical_path: Path,
    other_paths: list[Path],
    location: str | None = None,
) -> list[str]:
    """Live page NAMES (other than *canonical_path*/*other_paths*) that also
    identity-resolve to *merge_target_name*'s slug.

    Issue athenaeum#1635/#2118 ambiguity guard, factored out of ``merges
    propose-fold`` (:func:`athenaeum._cmd_merges._cmd_propose_fold`) so a
    second caller gets the IDENTICAL detection rather than a hand-rolled
    copy — issue athenaeum#2518 added that second caller
    (``_cmd_pending._resolve_fold_question``, the fold-QUESTION answer
    path), which was found to have skipped this guard entirely: without it,
    :func:`resolve_target_page` / :func:`athenaeum.merge_resolution.resolve_merge` silently take the
    first of :func:`find_identity_pages`' candidates (an arbitrary, but
    identical-on-both-sides, tie-break — see that function's own docstring)
    instead of refusing, which can target and tombstone a DIFFERENT live
    page than the one actually proposed as canonical.

    *other_paths* excludes itself from the collision set — a page being
    folded AWAY cannot make its own target ambiguous (issue athenaeum#2118).
    Empty list means unambiguous; non-empty means the caller must refuse
    (or, like ``propose-fold``, attempt its own narrower recovery) rather
    than let :func:`resolve_target_page` guess.
    """
    other_resolved = {resolved_path(p) for p in other_paths}
    canonical_resolved = resolved_path(canonical_path)
    return [
        fpath.name
        for fpath in find_identity_pages(merge_target_name, store, location=location)
        if resolved_path(fpath) != canonical_resolved and resolved_path(fpath) not in other_resolved
    ]


def fold_key_for_canonical(
    merge_target_name: str,
    store: storage.StorageFacade,
    *,
    canonical_path: Path,
    source_paths: list[Path],
    location: str | None = None,
) -> tuple[str | None, list[str]]:
    """The fold key that makes *canonical_path* the fold target, plus the source
    page NAMES that share its slug (issue athenaeum#4043).

    :func:`find_fold_target_collisions` leaves the sources out of the collision
    set, so with two live pages sharing a slug and one of them a source, no
    ambiguity is reported -- yet at approve time :func:`resolve_target_page`
    takes the first of :func:`find_identity_pages`' candidates, and a source
    that sorts first becomes the target while the canonical page is
    tombstoned into it.

    So when a source shares the slug the fold is keyed on the canonical page's
    filename stem, as ``propose-fold`` already does when a third live page
    collides. A bare-slug canonical's stem IS the slug, and the bare-slug file
    is always :func:`find_identity_pages`' first candidate, so its key stays
    *merge_target_name*.

    Returns ``(merge_target_name, [])`` when no source shares the slug,
    ``(key, names)`` when one does and *key* resolves to *canonical_path*, and
    ``(None, names)`` when no key resolves to it: the caller must refuse.
    """
    source_resolved = {resolved_path(p) for p in source_paths}
    colliding = [
        fpath.name
        for fpath in find_identity_pages(merge_target_name, store, location=location)
        if resolved_path(fpath) in source_resolved
    ]
    if not colliding:
        return merge_target_name, []
    stem = canonical_path.stem
    key = merge_target_name if slugify(stem) == slugify(merge_target_name) else stem
    target = resolve_target_page(key, store, location=location)
    if target is None or resolved_path(target) != resolved_path(canonical_path):
        return None, colliding
    return key, colliding


def find_merge_rejection_conflict(paths: list[Path]) -> tuple[Path, Path] | None:
    """First pair of *paths* mutually linked by ``merge_rejected_with:``, or
    ``None`` (issue athenaeum#2546, "honoured everywhere" — ``propose-fold``'s
    own refusal, before a proposal is ever queued).

    Reads each path's CURRENT frontmatter fresh (name, ``aliases:`` and
    ``merge_rejected_with:``) and delegates the actual pairwise check to
    :func:`athenaeum.declared_relationships.merge_rejection_conflict`, so
    this is a thin disk-reading adapter, not a second implementation of the
    match — alias-aware exactly like
    :func:`~athenaeum.declared_relationships.declared_relationship`, so a
    link recorded against one of *paths*' pre-rename name, or a page since
    folded into one of them, is still caught. A missing/unreadable file
    reads as an empty-identity page (never raises, never itself the cause
    of a false conflict).
    """
    facts: list[DeclaredRelationshipFacts] = []
    for p in paths:
        try:
            text = read_file_text(p)
        except READ_ERRORS:
            text = ""
        meta, _ = parse_frontmatter(text)
        if not isinstance(meta, dict):
            meta = {}
        name = meta.get("name")
        if not isinstance(name, str):
            name = ""
        rejected_raw = meta.get("merge_rejected_with")
        rejected = [str(r) for r in rejected_raw] if isinstance(rejected_raw, list) else []
        aliases = aliases_of(meta)
        facts.append(
            DeclaredRelationshipFacts(name=name, merge_rejected_with=rejected, aliases=aliases)
        )
    conflict = merge_rejection_conflict(facts)
    if conflict is None:
        return None
    i, j = conflict
    return paths[i], paths[j]


def resolve_target_page(
    merge_target_name: str,
    store: storage.StorageFacade,
    *,
    location: str | None = None,
) -> Path | None:
    """The single page a merge into *merge_target_name* folds INTO, or ``None``.

    The one target-resolution entry point shared by :func:`classify_write_kind`
    (proposal time) and
    :func:`athenaeum.merge_resolution.resolve_merge` (approve time), so the two can
    never disagree — issue athenaeum#1642's whole point. ``None`` means no
    page owns the slug, i.e. the merge must CREATE the target.

    When :func:`find_identity_pages` returns more than one candidate the first
    is taken, deterministically (bare-slug form, else lowest filename). That
    tie-break is arbitrary but it is the SAME arbitrary choice on both sides,
    which is what preserves the invariant; ``merges propose-fold`` refuses to
    queue an ambiguous fold in the first place.
    """
    pages = find_identity_pages(merge_target_name, store, location=location)
    if pages:
        return pages[0]
    # Issue athenaeum#2082: live pages win over tombstones. With NO live page,
    # a bare-slug tombstone is still returned, exactly as before, so the
    # fold's ``fold_target_is_tombstone`` guard keeps refusing it rather than
    # the slug silently reading as "create a new page".
    slug = slugify(merge_target_name)
    bare = store.directory("wiki", location=location) / f"{slug}.md" if slug else None
    if bare is not None and is_file(bare) and _is_tombstone_file(bare):
        return bare
    return None


def classify_write_kind(
    merge_target_name: str,
    store: storage.StorageFacade,
    *,
    location: str | None = None,
) -> str:
    """Classify a merge proposal by whether its target already exists.

    Returns ``"fold-into-existing"`` when a wiki page already owns the derived
    target slug, else ``"create-merged"`` (issue athenaeum#421). The existence
    check MUST mirror
    :func:`athenaeum.merge_resolution.resolve_merge`'s approve-time target resolution
    EXACTLY so a ``create-merged`` proposal can never later fail
    ``target_exists`` at approve, and a derived ``fold-into-existing``
    proposal can never later fail ``fold_target_missing``. Issue
    athenaeum#1642 makes that mirroring structural rather than a convention
    two call sites have to keep in step by hand: both sides now call
    :func:`resolve_target_page`, so "does a page own this slug" and "which
    file is it" are answered once, by identity (bare-slug **or**
    ``<uid>-<slug>.md`` keyed on the page's own ``uid:``) rather than by
    filename shape alone. Before that fix this side tested only
    ``wiki_root / f"{slugify(name)}.md"``, so a fold into a real
    ``<uid>-<slug>.md`` corpus page classified as ``create-merged`` and, on
    approve, created a duplicate page instead of folding.

    This is the single source of truth for the classification (issue
    athenaeum#748): :func:`write_pending_merge` derives ``write_kind`` from it so
    a caller cannot smuggle in a value that disagrees with reality, and
    :func:`athenaeum.merge._classify_merge_write_kind` delegates here so the
    proposal-time and write-time classifications can never drift apart. It
    lives in this module (not ``merge``) so ``write_pending_merge`` can reach
    it without reintroducing the ``pending_merges`` -> ``merge`` back-edge that
    issue athenaeum#640 dissolved.
    """
    if resolve_target_page(merge_target_name, store, location=location) is not None:
        return "fold-into-existing"
    return "create-merged"


_MISSING: Any = object()


def _make_id(sources: list[str], target_name: str, undone: str = "") -> str:
    """Stable id derived from source paths + merge target name.

    Stability contract: id stable across rationale/draft edits; changes
    when the source set or target name changes, or when the same merge is proposed
    again after it was undone: *undone* is the id it had before (athenaeum#4462).
    """
    key = "\n".join(sorted(sources)) + "\n" + target_name.strip()
    if undone:
        key += "\n" + undone
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def merge_proposal_id(
    wiki_dir: Path, sources: list[str], target_name: str
) -> tuple[str, str]:
    """``(id, id of the undone merge before it or "")`` for a proposal made now.

    A merge that was undone keeps its id, and with it the answer that approved it. The
    same merge proposed again is a new proposal (athenaeum#4462).
    """
    undone = ""
    merge_id = _make_id(sources, target_name)
    while was_undone(wiki_dir, merge_id):
        undone = merge_id
        merge_id = _make_id(sources, target_name, undone)
    return merge_id, undone


def _outer_draft_fence(draft_body: str) -> str:
    """Pick a ```markdown fence run longer than any backtick run in the body.

    The ``**Draft**:`` field wraps ``draft_body`` in a ```` ```markdown ````
    ... ```` ``` ```` fence. The reader closes that fence on the first bare
    backtick line whose length EXACTLY matches the opener (see
    :func:`_scan_fence_state`). A merged draft body synthesized by
    :func:`athenaeum.merge.synthesize_body` copies source-memory bodies
    verbatim, so it may itself contain a bare ```` ``` ```` code fence. If the
    outer fence used the same three backticks, that inner fence would close it
    prematurely — leaking the draft's ``## From `<scope>/<file>` `` subsections
    out as bogus top-level blocks that the reader then rejects as "malformed
    headers" and can never archive (issue athenaeum#394, the athenaeum#299/#303 regression).

    Choosing an outer fence one backtick longer than the longest run inside the
    body makes the nested-fence convention documented in the module docstring
    automatic instead of hand-maintained: an inner fence can never match the
    outer fence's length, so it can never close it.
    """
    longest_run = 0
    for match in re.finditer(r"`+", draft_body):
        longest_run = max(longest_run, len(match.group(0)))
    return "`" * max(3, longest_run + 1)


def _escape_quotes(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _unescape_quotes(value: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            out.append(value[i + 1])
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def render_block(
    *,
    merge_target_name: str,
    sources: list[str],
    rationale: str,
    draft_merged_body: str,
    confidence: float,
    created_at: str | None = None,
    write_kind: str = "create-merged",
    embedder: str | None = None,
    display_name: str | None = None,
    undone_before: str = "",
) -> str:
    """Render one pending-merge block as markdown.

    ``undone_before`` (athenaeum#4462): the id this merge had when it was made and undone.
    It gets its own ``**Undone before**:`` line, because the block's id is derived from it.

    Issue athenaeum#421: ``write_kind`` records the mechanical slug-collision
    classification decided at proposal time — ``create-merged`` (the target
    slug is free) or ``fold-into-existing`` (a wiki page already owns the
    slug). It is CLASSIFICATION only; the fold WRITE path is athenaeum#425.

    Issue athenaeum#1142: ``embedder`` — when a caller supplies one (the same
    value :mod:`athenaeum.clusters` stamps on a formed ``Cluster`` and athenaeum#1032
    already logs) — is rendered as its own ``**Embedder**:`` line. ``None``
    (the default) omits the line entirely, so a caller that never passes it
    (every pre-athenaeum#1142 call site, and the raw-intake C3 write path in
    :mod:`athenaeum.merge`, which is out of this issue's scope) renders a
    byte-identical block to before this change.

    Issue athenaeum#1170 code review: ``display_name`` — when a caller
    supplies one — is rendered as its own ``**Display name**:`` line, read
    back by :func:`athenaeum.decisions.merge_to_rich` in preference to
    ``merge_target_name`` when phrasing the reviewer-facing question. This
    lets a caller (:mod:`athenaeum.name_collisions`) pass a machine-shaped
    ``merge_target_name`` (a filename stem, for correct fold-target
    derivation) without the decision queue ever showing that stem to a
    human. ``None`` (the default) omits the line entirely, so every
    existing caller renders a byte-identical block to before this field
    existed.
    """
    today = created_at or date.today().isoformat()
    target_escaped = _escape_quotes(one_line(merge_target_name))
    sources = [one_line(s) for s in sources]
    sources_line = ", ".join(Path(s).name for s in sources) or "(none)"
    parts: list[str] = [
        f'## [{today}] Merge: "{target_escaped}"',
        f"- [ ] Approve this merge? Sources: {sources_line}",
        "",
        f"**Rationale**: {escape_block_text(rationale or '(none provided)')}",
        f"**Write kind**: {one_line(write_kind)}",
    ]
    if embedder:
        parts.append(f"**Embedder**: {one_line(embedder)}")
    if display_name:
        parts.append(f"**Display name**: {one_line(display_name)}")
    if undone_before:
        parts.append(f"**Undone before**: {one_line(undone_before)}")
    parts.append("**Sources**:")
    for src in sources:
        parts.append(f"- {src}")
    parts.append(f"**Confidence**: {confidence:.2f}")
    parts.append("**Draft**:")
    draft_merged_body = escape_draft_text(draft_merged_body)
    fence = _outer_draft_fence(draft_merged_body)
    parts.append(f"{fence}markdown")
    parts.append(draft_merged_body.rstrip("\n"))
    parts.append(fence)
    return "\n".join(parts)


def split_merge_blocks(text: str) -> list[str]:
    """:func:`_split_blocks_text`, done once per text within an answer pass."""
    return list(latest("merge blocks", text, lambda: _split_blocks_text(text)))


def _split_blocks_text(text: str) -> list[str]:
    """Split ``_pending_merges.md`` text into per-merge blocks.

    A block's ``**Draft**:`` field is a fenced ```` ```markdown ... ``` ````
    section whose CONTENTS may legitimately contain bare ``---`` lines
    (YAML frontmatter), ``## `` subheadings, or a nested fenced snippet
    (see the module docstring). While inside that fence, lines are never
    treated as block/paragraph delimiters — they are always appended as
    content. Fence tracking is shared with :func:`parse_merge_block` via
    :func:`_scan_fence_state` so the two can't diverge (athenaeum#292).

    Only a CANONICAL merge header (``## [DATE] Merge: "name"`` — the
    :data:`_HEADER_RE` shape) starts a new top-level block. A bare ``## ``
    line that is not a canonical header — most importantly the
    ``## From `<scope>/<file>` `` subsections that
    :func:`athenaeum.merge.synthesize_body` writes into a draft body — is
    NOT a block boundary: it is appended to the current block when one is
    open, or dropped as inter-block preamble when none is. This is what
    lets a draft whose fence was broken by an inner code fence (issue athenaeum#394)
    re-absorb its leaked ``## From`` subsections into the parent block
    instead of spraying thousands of "malformed header" warnings, and lets
    orphan ``## From`` fragments left behind by an already-archived merge
    drain out of the sidecar on the next rewrite rather than accreting
    forever.

    Delegates to the shared
    :func:`athenaeum.sidecar_blocks.split_blocks` (athenaeum#527) with the canonical
    merge header and the ```markdown fence-opener, so the pending-merges and
    pending-questions splitters share one implementation and cannot diverge
    again.
    """
    return split_blocks(
        text,
        block_header_re=_HEADER_RE,
        fence_open_re=MARKDOWN_FENCE_OPEN_RE,
        context="pending_merges",
    )


#: Issue athenaeum#2514 AC2: the block line a queue-hygiene sweep stamps an
#: archived proposal with, so :func:`athenaeum.prior_rulings.load_prior_rulings`
#: can later ask "have the source pages changed since this was archived?"
#: without consulting a clock. Named here because this module owns the
#: block format; the value it carries is computed by
#: :func:`source_content_digest` just below.
SOURCE_DIGEST_LINE_PREFIX = "**Source digest**:"


def resolve_source_path(
    source: str,
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    extra_roots: Callable[[], list[Path]] | None = None,
) -> Path | None:
    """The live file *source* names, or ``None`` when it names none.

    A stored source is normally an absolute path captured when the proposal
    was written, so a moved checkout invalidates it; the page's FILENAME
    under *wiki_root* is therefore tried as well -- the same basename-keyed
    fallback :func:`athenaeum.prior_rulings.source_key` relies on, and for
    the same reason (the wiki is flat, so the basename is the stable
    identity). A relative source is resolved against *wiki_root* too, which
    :func:`_classify_source` already documents as a real stored shape.

    *extra_roots* gives the roots of the extra surfaces; a caller with several sources
    hands one on for all (:func:`source_finder`), or the settings are loaded for each.
    """
    wiki_path = store.directory("wiki", location=location)
    direct = Path(source).expanduser()
    if not direct.is_absolute():
        direct = Path(wiki_path).expanduser() / direct
    if is_file(direct):
        return direct
    candidate = Path(wiki_path).expanduser() / Path(source).name
    if is_file(candidate):
        return candidate
    # athenaeum#2619: a page on an extra surface is part of the same lookup space.
    if extra_roots is None:
        extra_roots = extra_roots_once(store, location=location)
    for extra in extra_roots():
        rel = extra / Path(source)
        if not Path(source).is_absolute() and is_file(rel):
            return rel
        try:
            found = [p for p in list_files(storage.dir_view(extra)) if p.name == Path(source).name]
        except READ_ERRORS:
            found = []
        if found:
            return found[0]
    return None


def source_finder(
    store: storage.StorageFacade, *, location: str | None = None
) -> Callable[[str], Path | None]:
    """:func:`resolve_source_path` for many sources: the settings are loaded once, when the
    first one needs them (athenaeum#4574). For one pass, not to be kept."""
    roots = extra_roots_once(store, location=location)
    return lambda source: resolve_source_path(
        source, store=store, location=location, extra_roots=roots
    )


def source_content_digest(
    sources: Iterable[str],
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    page_digests: dict[Path, str] | None = None,
    find: Callable[[str], Path | None] | None = None,
) -> str:
    """A stable fingerprint of what every page in *sources* CONTAINS.

    Order-independent (sources fold in basename order) and
    location-independent (only the basename, never the stored absolute
    path, enters the hash), so it survives a moved checkout exactly as
    :func:`athenaeum.prior_rulings.source_key` does. A source naming no live
    file contributes the digest of empty bytes, so a page that disappears --
    or one that later reappears -- is itself a change.

    Deliberately content-based rather than clock-based (issue athenaeum#2514):
    a modification time is rewritten by a fresh clone and by any tool that
    rewrites a file byte-identically, so it answers "was this file touched",
    not "did this page change". The second question is the one the archived
    ruling asks.

    *page_digests* is an optional caller-owned memo of per-page digests,
    keyed by resolved path. :func:`athenaeum.prior_rulings.load_prior_rulings`
    passes one because the same page recurs across archived blocks by
    construction -- the driving case is a single pair re-proposed and
    re-archived on 19 consecutive nights. Pass ``None`` (the default) for a
    one-shot call; a caller that reuses a memo across two different instants
    would be comparing one instant's bytes against another's, so the memo is
    deliberately the caller's to scope rather than module state.

    *find* is the caller's :func:`source_finder`, for a caller with many digests to take.
    """
    find = find or source_finder(store, location=location)
    parts: list[bytes] = []
    for source in sorted(set(sources), key=lambda s: Path(s).name):
        path = find(source)
        digest = page_digests.get(path) if page_digests is not None and path else None
        if digest is None:
            data = b""
            if path is not None:
                try:
                    data = read_file_bytes(path)
                except OSError:  # pragma: no cover - raced deletion
                    data = b""
            digest = hashlib.sha256(data).hexdigest()
            if page_digests is not None and path is not None:
                page_digests[path] = digest
        parts.append(
            Path(source).name.encode("utf-8") + b"\x00" + digest.encode("ascii")
        )
    return hashlib.sha256(b"\x00".join(parts)).hexdigest()


def _refuse_foreign_store(
    store: storage.StorageFacade, merges_path: os.PathLike[str] | str
) -> None:
    """Raise ``ValueError`` unless *store* is the store that holds *merges_path*.

    The queue writers take the queue file by path and the store by argument
    (athenaeum#3919). A store over another root would split the two: the file is
    rewritten in one root while the gate, the fold targets or the archive digest
    read another. The check is by the path's text against the store's roots.
    """
    if not storage.owns_path(store, os.path.abspath(os.fspath(merges_path))):
        raise ValueError(
            f"the store given does not hold {os.fspath(merges_path)!r}: pass the store "
            "of the knowledge root the merge queue belongs to"
        )


def _archive_trailer(
    sources: Iterable[str],
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    disposition: Literal["Retired", "Archived"],
    ts: str,
    detail: str,
) -> str:
    """The trailer EVERY archive writer appends to a block it moves out of
    the live sidecar: a source digest, then the disposition line.

    One renderer rather than four f-strings (issue athenaeum#2514 review).
    The digest is a property of the ARCHIVE FORMAT, not of one writer:
    :func:`parse_merge_block` reads ``**Retired**:`` and ``**Archived**:``
    generically into :attr:`PendingMerge.archived_at`, so
    :func:`athenaeum.prior_rulings.load_prior_rulings` mints an ``archived``
    ruling for a block from ANY of these writers. A writer that skipped the
    digest would therefore mint a ruling nothing can ever prove stale —
    permanent suppression of that source set, with no recovery even after a
    source page changes. Routing all four through here is what makes
    "an archive binds until a source page changes" true of every archive
    this code writes, rather than only of the queue-hygiene sweep.

    NOT used by :func:`ingest_resolved_merges`, which archives blocks a
    HUMAN resolved. Those carry a ``**Decision**:`` line, so
    ``load_prior_rulings`` reads them as the human ruling they are and never
    reaches the archived-ruling branch at all; a digest there would be
    inert bytes.

    *detail* is the caller's own reason text (``gate: ...``,
    ``satisfied: ...``, a retirement reason) and may be empty.
    """
    digest = source_content_digest(sources, store=store, location=location)
    tail = f" — {detail}" if detail else ""
    return f"{SOURCE_DIGEST_LINE_PREFIX} {digest}\n**{disposition}**: {ts}{tail}\n"


def parse_merge_block(block_text: str) -> PendingMerge | None:
    """:func:`_parse_block_text`, done once per block within an answer pass."""
    # A block of a file the pass still holds is not parsed again. No caller
    # changes a parsed proposal in place, so the object is shared.
    for parsed in kept("merges"):
        if block_text in parsed:
            return cast("PendingMerge | None", parsed[block_text])
    return _parse_block_text(block_text)


def _parse_block_text(block_text: str) -> PendingMerge | None:
    lines = block_text.splitlines()
    if not lines:
        return None
    header_match = _HEADER_RE.match(lines[0])
    if not header_match:
        log.warning("Skipping merge block with malformed header: %r", lines[0][:80])
        return None
    target_name = _unescape_quotes(header_match.group("target"))
    created_at = header_match.group("date")

    # First non-blank checkbox line determines resolved state.
    resolved = False
    cb_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "":
            continue
        m = CHECKBOX_RE.match(lines[idx])
        if m:
            resolved = m.group("state").lower() == "x"
            cb_idx = idx
        break
    if cb_idx is None:
        log.warning("Skipping merge block without checkbox: %r", lines[0][:80])
        return None

    rationale = ""
    confidence = 0.0
    sources: list[str] = []
    draft_lines: list[str] = []
    decision = ""
    note = ""
    write_kind = "create-merged"
    answered_at = ""
    auto_applied = False
    embedder = ""
    display_name = ""
    undone_before = ""
    archived_at = ""
    archive_reason = ""
    source_digest = ""

    in_sources = False
    in_draft = False
    fence_len = 0

    for raw_line in lines[cb_idx + 1 :]:
        s = raw_line.strip()
        if in_draft:
            new_fence_len = _scan_fence_state(raw_line, fence_len)
            if fence_len:
                if new_fence_len == 0:
                    fence_len = 0
                    in_draft = False
                    continue
                draft_lines.append(raw_line)
                continue
            if new_fence_len:
                fence_len = new_fence_len
                continue
            # Fence opened with no leading marker — accept any content
            # until the next ``**Key**:`` line or block end.
            if s.startswith("**"):
                in_draft = False
            else:
                draft_lines.append(raw_line)
                continue
        if s.startswith("**Rationale**:"):
            in_sources = False
            rationale = s.removeprefix("**Rationale**:").strip()
            continue
        if s.startswith("**Write kind**:"):
            in_sources = False
            parsed_kind = s.removeprefix("**Write kind**:").strip()
            if parsed_kind:
                write_kind = parsed_kind
            continue
        if s.startswith("**Confidence**:"):
            in_sources = False
            raw = s.removeprefix("**Confidence**:").strip()
            try:
                confidence = float(raw)
            except (TypeError, ValueError):
                confidence = 0.0
            continue
        if s.startswith("**Sources**:"):
            in_sources = True
            continue
        if s.startswith("**Draft**:"):
            in_sources = False
            in_draft = True
            fence_len = 0
            continue
        if s.startswith("**Decision**:"):
            in_sources = False
            decision = s.removeprefix("**Decision**:").strip()
            continue
        if s.startswith("**Note**:"):
            in_sources = False
            note = s.removeprefix("**Note**:").strip()
            continue
        if s.startswith("**Auto-applied**:"):
            in_sources = False
            auto_applied = s.removeprefix("**Auto-applied**:").strip().lower() == "true"
            continue
        if s.startswith("**Embedder**:"):
            in_sources = False
            embedder = s.removeprefix("**Embedder**:").strip()
            continue
        if s.startswith("**Display name**:"):
            in_sources = False
            display_name = s.removeprefix("**Display name**:").strip()
            continue
        if s.startswith("**Undone before**:"):
            in_sources = False
            undone_before = s.removeprefix("**Undone before**:").strip()
            continue
        if s.startswith("**Answered at**:"):
            in_sources = False
            answered_at = s.removeprefix("**Answered at**:").strip()
            continue
        if s.startswith(SOURCE_DIGEST_LINE_PREFIX):
            in_sources = False
            source_digest = s.removeprefix(SOURCE_DIGEST_LINE_PREFIX).strip()
            continue
        if s.startswith("**Retired**:") or s.startswith("**Archived**:"):
            # Issue athenaeum#2514 AC2: a queue-hygiene disposition, not a
            # human decision. Both spellings are the same fact to a reader
            # (the block is in the archive and nobody answered it); only
            # the reason text after the em dash differs, and a bare
            # ``**Archived**: <ts>`` (the shape ingest_resolved_merges
            # writes) simply carries no reason.
            in_sources = False
            prefix = "**Retired**:" if s.startswith("**Retired**:") else "**Archived**:"
            raw_disposition = s.removeprefix(prefix).strip()
            archived_at, _, archive_reason = raw_disposition.partition(" — ")
            archived_at = archived_at.strip()
            archive_reason = archive_reason.strip()
            continue
        if in_sources and s.startswith("- "):
            sources.append(s[2:].strip())
            continue
        if in_sources and not s:
            continue
        if in_sources:
            in_sources = False

    draft_body = "\n".join(draft_lines).strip("\n")

    return PendingMerge(
        id=_make_id(sources, target_name, undone_before),
        merge_target_name=target_name,
        sources=sources,
        rationale=rationale,
        draft_merged_body=draft_body,
        confidence=confidence,
        created_at=created_at,
        resolved=resolved,
        raw_block=block_text,
        decision=(
            "approve"
            if decision == "approve"
            else (
                "reject"
                if decision == "reject"
                else "attach-as-subpage" if decision == "attach-as-subpage" else ""
            )
        ),
        note=note,
        write_kind=write_kind,
        auto_applied=auto_applied,
        embedder=embedder,
        display_name=display_name,
        undone_before=undone_before,
        answered_at=answered_at,
        archived_at=archived_at,
        archive_reason=archive_reason,
        source_digest=source_digest,
    )


def parse_pending_merges_text(text: str) -> list[PendingMerge]:
    """Parse the TEXT of a ``_pending_merges.md`` into :class:`PendingMerge` objects.

    The file-free half of :func:`parse_pending_merges`, for callers that already
    hold the text (athenaeum#2929: the record merge reads two versions of the
    file from a store and has no path to hand).
    """
    blocks = split_merge_blocks(text)
    parsed = latest("merges", text, lambda: {b: parse_merge_block(b) for b in blocks})
    return [pm for b in blocks if (pm := parsed[b]) is not None]


def unparsed_pending_merge_block_count(text: str) -> int:
    """How many blocks in *text* :func:`parse_pending_merges_text` would skip.

    A skipped block (malformed header, no checkbox) is silently absent from the
    parsed list, so a caller that rewrites the file from the parsed list would
    delete it. The record merge uses this count to refuse that.
    """
    return sum(1 for b in split_merge_blocks(text) if parse_merge_block(b) is None)


def render_pending_merges(merges: Sequence[PendingMerge]) -> str:
    """Render *merges* as the text of a ``_pending_merges.md``.

    Each block is its parsed ``raw_block`` verbatim, under the ``# Pending
    Merges`` header and joined with the ``---`` separator every writer in this
    module uses, so a parse then render round-trips a block byte for byte.
    """
    return "\n\n---\n\n".join(["# Pending Merges", *(m.raw_block for m in merges)]) + "\n"


def parse_pending_merges(merges_path: Path) -> list[PendingMerge]:
    """Parse ``_pending_merges.md`` into :class:`PendingMerge` objects."""
    if not file_present(merges_path):
        return []
    with reading(str(merges_path)):
        return parse_pending_merges_text(read_file_text(merges_path))


#: The step that re-audits one page before a proposal naming it is written
#: (athenaeum#3333). Called with the arguments ``audit_on_touch`` takes, and
#: returns its verdict, or ``None`` when it skipped the page.
AuditStep = Callable[..., Any]


@dataclass(frozen=True)
class MergeTexts:
    """The texts of a proposal somebody else wrote: all but its sources and target name."""

    draft: str
    rationale: str
    display_name: str | None = None


#: The step that withholds private values from a new proposal (athenaeum#4561), called with
#: its texts, sources, store and location. ``None`` from it means: queue nothing now.
WithholdStep = Callable[
    [MergeTexts, "list[str]", storage.StorageFacade, "str | None"], "MergeTexts | None"
]


def write_pending_merge(
    merges_path: Path,
    *,
    merge_target_name: str,
    sources: list[str],
    rationale: str,
    draft_merged_body: str,
    confidence: float,
    created_at: str | None = None,
    write_kind: str | None = None,
    embedder: str | None = None,
    display_name: str | None = None,
    audit: AuditStep | None = None,
    audit_client: Any = None,
    audit_model: str = "",
    audit_counters: Any = None,
    audit_freshness_hours: float | None = None,
    audit_now: "Callable[[], datetime] | None" = None,
    store: storage.StorageFacade,
    location: str | None = None,
    replace_open: bool = False,
    for_rejection: bool = False,
    withhold: WithholdStep | None = None,
) -> str:
    """Append one merge-proposal block to ``_pending_merges.md``.

    ``store`` and ``location`` (athenaeum#3919): the store, and the location in it,
    whose wiki holds *merges_path*. The write-kind classification reads the wiki
    through them.

    ``audit`` (athenaeum#3333) is the step that re-audits one page; the
    caller passes it, because this record writer imports no routine. Every
    caller in ``src/`` passes ``audit_on_touch``. ``None`` (the default)
    means no audit.

    ``audit_client`` / ``audit_model`` / ``audit_counters`` /
    ``audit_freshness_hours`` / ``audit_now`` (issue athenaeum#1627) are what
    that step is called with. When both ``audit`` and ``audit_counters`` are
    given, every page named in *sources* is re-audited BEFORE this proposal
    block is written — see :func:`_audit_pending_merge_sources` below.
    ``audit_counters=None`` (every pre-athenaeum#1627 caller) disables the
    hook entirely.

    Returns the rendered block text (without surrounding separator).
    Creates the file lazily with a ``# Pending Merges`` header. Idempotent:
    if a block with the same id already exists in the file (resolved or
    not), nothing is appended. A merge that was undone does not count: it is
    proposed under a new id (:func:`merge_proposal_id`, athenaeum#4462).

    ``withhold`` (athenaeum#4561) is the step that takes private values out of the texts;
    the caller passes it, as it passes ``audit``, and every caller in ``src/`` passes
    ``merge_texts``. When a value cannot be put away now, nothing is queued and ``""`` is
    returned.

    ``replace_open`` (athenaeum#4152): when an UNRESOLVED name-collision block
    with the same id already exists and its rationale or draft differs, rewrite
    it in place (keeping its date) instead of skipping. Draft differences in
    engine bookkeeping keys alone do not count.

    Issue athenaeum#421: ``write_kind`` carries the slug-collision
    classification (``create-merged`` | ``fold-into-existing``).

    Issue athenaeum#1142: ``embedder`` — when supplied — is rendered as a
    ``**Embedder**:`` line (see :func:`render_block`). ``None`` (the
    default) omits it, so a caller that doesn't pass it (e.g. the
    raw-intake C3 write path in :mod:`athenaeum.merge`) writes a
    byte-identical block to before this parameter existed.

    Issue athenaeum#1170 code review: ``display_name`` — when supplied — is
    rendered as a ``**Display name**:`` line (see :func:`render_block`) and
    read back by :func:`athenaeum.decisions.merge_to_rich` in preference to
    ``merge_target_name`` for the reviewer-facing question. ``None`` (the
    default) omits it, so every existing caller writes a byte-identical
    block to before this parameter existed.

    Issue athenaeum#748: ``write_kind`` is DERIVED here, not trusted from the
    caller. The classification is computed from whether the target slug
    already exists under the wiki root (``merges_path.parent`` — the same
    root
    :func:`athenaeum.merge_resolution.resolve_merge` resolves the approve-time target path against
    by default), so a proposal for a slug that does not exist is always
    ``create-merged`` regardless of what the caller passes, and one whose
    slug exists is always ``fold-into-existing``. The parameter is retained
    only as a validated override: passing a ``write_kind`` that DISAGREES
    with the derived classification **fails closed** with a :class:`ValueError`
    rather than storing a block whose ``fold-into-existing`` value would, at
    approve time, delete every source page (the destructive misclassification
    that motivated this issue). ``None`` (the default) simply uses the derived
    value. Passing an unrecognized ``write_kind`` string also fails closed.

    Issue athenaeum#2212: an empty (or whitespace-only) ``draft_merged_body``
    on a proposal whose DERIVED ``write_kind`` is ``fold-into-existing``
    also fails closed with a :class:`ValueError`, for the mirror reason —
    :func:`athenaeum.merge_resolution._apply_fold_into_existing` step 1 writes the draft over the
    pre-existing canonical page, so an empty draft blanks it at approve
    time. ``create-merged`` is unaffected (nothing exists to overwrite).
    """
    if not isinstance(store, storage.StorageFacade):
        raise TypeError(
            f"write_pending_merge(store=) takes a StorageFacade, not {type(store).__name__} "
            "(athenaeum#3919)"
        )
    _require_queue_in_location(merges_path, store, location)
    dead = tombstoned_sources(sources)
    # athenaeum#4154: a rejection of a retired+live pair is still recorded (retirement
    # is reversible), so the block carrying it is written unless the pair is settled.
    if dead and not (for_rejection and not sources_are_settled(sources)):
        # athenaeum#4154: there is nothing left to merge, so nothing is queued.
        log.info("pending_merges: not proposing, tombstoned source(s): %s", ", ".join(dead))
        return ""
    derived_write_kind = classify_write_kind(merge_target_name, store, location=location)
    if write_kind is None:
        write_kind = derived_write_kind
    elif write_kind not in WRITE_KINDS:
        raise ValueError(
            f"write_kind must be one of {WRITE_KINDS!r}, got {write_kind!r}"
        )
    elif write_kind != derived_write_kind:
        raise ValueError(
            "write_kind mismatch (athenaeum#748): caller passed "
            f"{write_kind!r} but target slug "
            f"{slugify(merge_target_name)!r} classifies as "
            f"{derived_write_kind!r} under {merges_path.parent}. "
            "Refusing to store a misclassified proposal — a wrong "
            "'fold-into-existing' deletes the source pages at approve time. "
            "Pass write_kind=None to derive it, or correct merge_target_name."
        )
    if write_kind == "fold-into-existing" and not draft_merged_body.strip():
        raise ValueError(
            "draft_merged_body is empty (athenaeum#2212): target slug "
            f"{slugify(merge_target_name)!r} classifies as "
            f"{derived_write_kind!r} under {merges_path.parent}, so the target "
            "IS an existing canonical page and approving this proposal writes "
            "draft_merged_body straight over it "
            "(:func:`_apply_fold_into_existing` step 1). Refusing to store a "
            "proposal whose approval would blank that page — the same "
            "fail-closed reasoning as the write_kind mismatch above "
            "(athenaeum#748), for the mirror destructive case: there the "
            "misclassification loses the SOURCE pages, here the empty draft "
            "loses the TARGET. Pass the canonical page's current text "
            "verbatim (a fold's value is alias bookkeeping + source "
            "tombstoning, not a body rewrite — see "
            "``merges propose-fold``'s default) or a real merged body."
        )
    if audit is not None and audit_counters is not None:
        _audit_pending_merge_sources(
            sources,
            audit=audit,
            client=audit_client,
            model=audit_model,
            counters=audit_counters,
            freshness_hours=audit_freshness_hours,
            now=audit_now,
        )
    if withhold is not None:
        texts = withhold(
            MergeTexts(draft_merged_body, rationale, display_name), sources, store, location
        )
        if texts is None:
            return ""
        draft_merged_body, rationale = texts.draft, texts.rationale
        display_name = texts.display_name
    block_id, undone_before = merge_proposal_id(merges_path.parent, sources, merge_target_name)
    block = render_block(
        merge_target_name=merge_target_name,
        sources=sources,
        rationale=rationale,
        draft_merged_body=draft_merged_body,
        confidence=confidence,
        created_at=created_at,
        write_kind=write_kind,
        embedder=embedder,
        display_name=display_name,
        undone_before=undone_before,
    )

    already_present = False

    def append_block(text: str | None) -> str | None:
        nonlocal already_present
        already_present = False
        if text is None:
            return "# Pending Merges\n\n" + block + "\n"
        if block_id in {pm.id for pm in parse_pending_merges_text(text)}:
            replaced = _replace_open_block(text, block_id, block) if replace_open else None
            already_present = replaced is None
            return replaced
        return text.rstrip() + "\n\n---\n\n" + block + "\n"

    cas_rewrite(merges_path, append_block)
    if already_present:
        log.info("pending_merges: id %s already present; skipping", block_id)
    return block


def _replace_open_block(text: str, block_id: str, block: str) -> str | None:
    """*text* with the open name-collision block *block_id* replaced by *block*.

    ``None`` when there is nothing to replace: no open block the scan wrote and
    nobody edited, or it already says the same thing.
    """
    from athenaeum.merge_drop_guard import may_replace

    new = parse_merge_block(block)
    blocks = split_merge_blocks(text)
    for index, old_block in enumerate(blocks):
        old = parse_merge_block(old_block)
        if old is None or old.id != block_id or new is None:
            continue
        if not old.rationale.startswith(NAME_COLLISION_RATIONALE_PREFIX):
            return None
        if not may_replace(old, new):
            continue
        blocks[index] = block.replace(f"## [{new.created_at}]", f"## [{old.created_at}]", 1)
        return "\n\n---\n\n".join(["# Pending Merges", *blocks]) + "\n"
    return None


def _audit_pending_merge_sources(
    sources: list[str],
    *,
    audit: AuditStep,
    client: Any,
    model: str,
    counters: Any,
    freshness_hours: float | None,
    now: "Callable[[], datetime] | None",
) -> None:
    """Re-audit each page in *sources* before its merge proposal is written
    (issue athenaeum#1627 plan step 3). *audit* is the caller's audit step,
    ``audit_on_touch`` for every caller in ``src/``.

    Reads/writes each page directly using the SAME parse-frontmatter ->
    mutate-dict -> render-frontmatter -> atomic-write idiom this module
    already uses for its own sidecar file (and every other in-place page
    editor in this codebase — see :mod:`athenaeum.audit`'s module
    docstring). :func:`athenaeum.audit.apply_verdict_to_meta` (called
    inside that step) is the ONE
    stamping implementation; this loop only re-reads/writes the file, it
    does not duplicate that mutation logic.

    Never raises and never blocks the proposal write that follows: a
    source that cannot be read, or carries no ``uid:``, is silently
    skipped (nothing to audit/stamp), matching every other best-effort
    page scan in this codebase; the audit step itself never raises either.
    """
    for raw_path in sources:
        path = Path(raw_path)
        try:
            text, version = read_text_versioned(path)
        except READ_ERRORS:
            continue
        if text is None:
            continue
        meta, body = parse_frontmatter(text)
        uid = meta.get("uid") if meta else None
        if not isinstance(uid, str) or not uid.strip():
            continue
        before = copy.deepcopy(meta)

        call_kwargs: dict[str, Any] = {}
        if freshness_hours is not None:
            call_kwargs["freshness_hours"] = freshness_hours
        verdict = audit(
            client,
            uid=uid,
            path=path,
            meta=meta,
            body=body,
            model=model,
            counters=counters,
            now=now,
            **call_kwargs,
        )
        if verdict is not None and verdict.error is None:
            stamped = {k: v for k, v in meta.items() if k not in before or before[k] != v}
            dropped = [k for k in before if k not in meta]

            def restamp(current: str) -> str | None:
                # The page changed since it was read: apply the audit's own changes
                # (what it set or removed) to the page as it is now.
                fresh_meta, fresh_body = parse_frontmatter(current)
                fresh_meta = dict(fresh_meta or {})
                fresh_meta.update(stamped)
                for key in dropped:
                    fresh_meta.pop(key, None)
                return render_frontmatter(fresh_meta) + "\n" + fresh_body

            write_or_replan(path, render_frontmatter(meta) + "\n" + body, version, restamp)


def _preview_draft_body(draft_merged_body: str, preview_chars: int) -> tuple[str, bool]:
    """Bound ``draft_merged_body`` to ``preview_chars``.

    Returns ``(text, truncated)``. When the body already fits, ``text`` is
    returned byte-identical (no truncation marker appended) so a normal-sized
    merge's payload is unchanged from before this cap existed (issue athenaeum#431).
    ``preview_chars <= 0`` disables truncation (the resolver already coerces
    non-positive config values back to the default, so this is a defensive
    fallback, not a normal path).
    """
    if preview_chars <= 0 or len(draft_merged_body) <= preview_chars:
        return draft_merged_body, False
    return draft_merged_body[:preview_chars], True


def list_pending_merges(
    merges_path: Path,
    *,
    config: dict | None = None,
    full_body: bool = False,
    shows: Callable[[PendingMerge], bool] | None = None,
    shown_as: Callable[[Any], Any] | None = None,
) -> list[dict]:
    """Return unresolved merges as MCP-friendly dicts.

    *shows* leaves out each merge it answers false for; ``None`` lists them all.
    *shown_as* is what a text is to a remote caller; the draft is cut and measured after it.

    Issue athenaeum#431 (read-path defense-in-depth, complementing the athenaeum#400 write-path
    ``max_merge_sources`` suppression): a single oversized pending merge — the
    withdrawn runaway that prompted this issue had a ~878 KB draft body — blew
    out the payload of every ``list_pending_merges`` call because
    ``draft_merged_body`` was returned in full, unbounded. By default this
    truncates ``draft_merged_body`` to
    :func:`athenaeum.merge_settings.resolve_merge_body_preview_chars` (env > yaml
    ``librarian.merge_body_preview_chars`` > 2000) characters and adds
    ``draft_merged_body_truncated: True`` plus the untruncated
    ``draft_merged_body_full_length`` so a caller can tell a preview from the
    real thing and decide whether to re-fetch in full.

    Args:
        merges_path: Path to ``wiki/_pending_merges.md``.
        config: Resolved athenaeum config dict (as from
            :func:`athenaeum.storage.load_config`), or ``None`` to use the
            resolver's env/default fallback with no yaml override.
        full_body: When ``True``, skip truncation entirely and return the
            complete ``draft_merged_body`` for every item — the on-demand
            escape hatch for a caller that specifically needs the full draft
            (e.g. immediately before approving a merge).

    A body already at or under the cap is returned byte-identical to the
    pre-athenaeum#431 behavior (no truncation marker fields added beyond the two
    always-present booleans/lengths), so normal-sized merges are unaffected.
    """
    from athenaeum.merge_settings import resolve_merge_body_preview_chars

    preview_chars = resolve_merge_body_preview_chars(config)
    out = []
    for pm in parse_pending_merges(merges_path):
        if pm.resolved or (shows is not None and not shows(pm)):
            continue
        full = pm.draft_merged_body if shown_as is None else shown_as(pm.draft_merged_body)
        if full_body:
            body, truncated = full, False
        else:
            body, truncated = _preview_draft_body(full, preview_chars)
        out.append(
            {
                "id": pm.id,
                "merge_target_name": pm.merge_target_name,
                "sources": list(pm.sources),
                "rationale": pm.rationale,
                "draft_merged_body": body,
                "draft_merged_body_truncated": truncated,
                "draft_merged_body_full_length": len(full),
                "confidence": pm.confidence,
                "created_at": pm.created_at,
                "write_kind": pm.write_kind,
                "embedder": pm.embedder,
            }
        )
    return out


#: Phrase every ``fold_widen_impossible`` question carries (issue
#: athenaeum#2069), shared by the raiser, the stale-question withdrawal and the
#: answer read-back (issue athenaeum#2115) so the three cannot drift.
_WIDEN_QUESTION_PHRASE = "cannot auto-widen its"


def widen_questions_for(
    pending_path: Path, proposal_id: str, dimension_name: str | None = None
) -> list[Any]:
    """Every block in *pending_path* that is a widen question raised for
    *proposal_id* (optionally narrowed to one dimension). The proposal id is
    matched on the ``(proposal <id>)`` text the raiser writes into the
    block's description, because one canonical can be the target of several
    proposals and ``entity`` alone cannot tell them apart."""
    if not file_present(pending_path):
        return []
    try:
        questions = parse_pending_questions(pending_path)
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    marker = f"its {dimension_name!r} coordinate" if dimension_name else ""
    return [
        pq
        for pq in questions
        if _WIDEN_QUESTION_PHRASE in pq.question
        and f"(proposal {proposal_id})" in engine_text(pq)
        and marker in pq.question
    ]


def withdraw_widen_questions_for_proposals(
    pending_path: Path, proposal_ids: list[str], outcome: str
) -> None:
    """Resolve every OPEN widen question naming any of *proposal_ids* with a
    "superseded" outcome (issue athenaeum#2115) — the proposal was applied or
    archived, so nobody needs to answer it. Same
    :func:`athenaeum.answers.resolve_by_id` path as a human answer, so the
    next ``ingest-answers`` archives the block. Best-effort and silent: this
    is cleanup, never a precondition for the apply/archive that triggered it.
    """
    for proposal_id in proposal_ids:
        for pq in widen_questions_for(pending_path, proposal_id):
            if pq.answered:
                continue
            resolve_by_id(
                pending_path,
                pq.id,
                f"Superseded (athenaeum#2115): proposal {proposal_id} {outcome}; "
                "this question no longer needs an answer.",
            )


def archive_stale_merge_block(
    merges_path: Path,
    block_text: str,
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    remaining_blocks: list[str],
    reason: str,
    now: datetime | None = None,
) -> None:
    """Move one unresolved block straight to ``_pending_merges_archive.md``.

    Issue athenaeum#2072: used by :func:`athenaeum.merge_resolution.resolve_merge`'s
    ``fold_source_already_tombstoned`` handling. That refusal is
    PERMANENT — a tombstone's ``folded_into`` is set once and never
    re-pointed at a different canonical (see
    :func:`athenaeum.merge_resolution._apply_fold_into_existing`'s step -1b) — so leaving the block
    queued would make every subsequent ``ingest-answers`` tick re-attempt
    the identical, never-succeeding fold forever (the triggering
    decision-answer file under ``raw/answers/`` is never deleted — see
    :func:`athenaeum.decision_answers.apply_decision_answers`). Mirrors
    :func:`revalidate_pending_merges`'s "append a ``**Retired**:`` line,
    move to ``_pending_merges_archive.md``, never delete" discipline
    exactly, for one block identified by its caller-computed replacement
    primary-file contents (*remaining_blocks* — every OTHER block,
    untouched) rather than re-deriving them here.

    *store* (with *location*, when that is not the default wiki) is the store whose
    wiki holds *merges_path* (athenaeum#3919). The archive trailer's source digest
    reads the pages through it.
    """
    ts = now_iso(now)
    # Issue athenaeum#2514 review: this writer stamps the same source digest
    # the queue-hygiene sweep does. Without it this archive would bind the
    # proposers forever (see `_archive_trailer`). A tombstoned source is a
    # permanent refusal TODAY, but "permanent" is a fact about the pages,
    # not about this block: un-tombstoning a source changes its bytes, the
    # digest stops matching, and the pair becomes askable again. Encoding
    # the permanence in an unprovable archive instead would make it
    # irreversible, which is a stronger claim than the refusal supports.
    archived_pm = parse_merge_block(block_text)
    archived_block = block_text + "\n\n" + _archive_trailer(
        archived_pm.sources if archived_pm is not None else [],
        store=store,
        location=location,
        disposition="Retired",
        ts=ts,
        detail=reason,
    )

    def without_archived(text: str | None) -> str | None:
        # Every OTHER block, from the file as it is now (so a block another writer
        # added meanwhile survives). Without a parseable block to match on, the
        # caller's own list is all there is.
        if archived_pm is None or text is None:
            kept = remaining_blocks
        else:
            kept = [
                b
                for b in split_merge_blocks(text)
                if (pm := parse_merge_block(b)) is None or pm.id != archived_pm.id
            ]
        return "\n\n---\n\n".join(["# Pending Merges", *kept]) + "\n"

    cas_rewrite(merges_path, without_archived)

    withdraw_widen_questions_for_proposals(
        merges_path.parent / "_pending_questions.md",
        [archived_pm.id] if archived_pm is not None else [],
        "was archived",
    )

    _prepend_archived(merges_path.parent / "_pending_merges_archive.md", archived_block)


#: Archive-reason prefix of a proposal replaced by another one. Such an archive
#: is bookkeeping, never a ruling on the pages (see ``prior_rulings``).
SUPERSEDED_REASON_PREFIX = "superseded by "


def supersede_pending_merges(
    merges_path: Path,
    keep_id: str,
    *,
    store: storage.StorageFacade,
    location: str | None = None,
) -> list[str]:
    """Archive every open proposal that the open proposal *keep_id* covers.

    Covered (athenaeum#4153): a proposal the name-collision scan wrote, whose
    source paths are a subset of *keep_id*'s. Another writer's proposal is never
    archived. Returns the archived ids.
    """
    text, _version = read_text_versioned(merges_path)
    if text is None:
        return []
    parsed = [(block, parse_merge_block(block)) for block in split_merge_blocks(text)]
    keep = next((pm for _b, pm in parsed if pm is not None and pm.id == keep_id), None)
    if keep is None or keep.resolved:
        return []
    covering = {str(Path(s)) for s in keep.sources}
    archived: list[str] = []
    for block, pm in parsed:
        if pm is None or pm.resolved or pm.id == keep_id:
            continue
        if not pm.rationale.startswith(NAME_COLLISION_RATIONALE_PREFIX):
            continue
        paths = {str(Path(s)) for s in pm.sources}
        if not paths or not paths <= covering:
            continue
        archive_stale_merge_block(
            merges_path,
            block,
            store=store,
            location=location,
            remaining_blocks=[b for b, other in parsed if other is None or other.id != pm.id],
            reason=f"{SUPERSEDED_REASON_PREFIX}{keep_id}",
        )
        archived.append(pm.id)
    return archived


def ingest_resolved_merges(
    merges_path: Path,
    *,
    store: storage.StorageFacade,
    config: dict | None = None,
    edit: Any = None,
) -> int:
    """Move resolved (``[x]``) blocks from primary file to archive.

    Issue athenaeum#3295: under an ``access:`` block a ``[x]`` is archived only when the
    RECORDED actor of the edit holds ``approve``: the operator for a hand edit
    here, or (``edit``, an :class:`athenaeum.access.acts.SyncedEdit`) the
    signing installation of one that arrived by sync, never the scheduled
    librarian that runs this. A quarantined edit archives nothing. Without
    an ``access:`` block nothing changes (``config`` is read from the knowledge
    root when not given; a config that fails to load archives nothing).

    Same shape as :func:`athenaeum.answer_ingest.ingest_answers` for the
    questions sidecar. Idempotent. Returns the number of merges archived
    on this run.

    Also COMPACTS the primary file every run: it is rewritten from the
    blocks :func:`split_merge_blocks` still recognizes as canonical merge
    blocks, which drops any orphan ``## From`` fragments a broken draft
    fence leaked in an earlier version (issue athenaeum#394). The recomposed form
    is stable — re-splitting it yields the same blocks — so once the
    backlog has drained the file stops changing and no needless rewrite
    happens. This is what makes the 13 MB regressed sidecar shrink on the
    next run instead of only when a human happens to resolve a merge.

    *store* is the store of the knowledge root that holds *merges_path*
    (athenaeum#3919): the gate's config and recorded-actor check read the root
    through it, not the wiki.
    """
    from athenaeum import access as _access

    _refuse_foreign_store(store, merges_path)
    knowledge_root = merges_path.parent.parent
    if config is None:
        # A caller that passes no config gets the one the knowledge root has; one that
        # exists but cannot be read or parsed fails closed rather than reading as single-user.
        try:
            config = _access.acts.load_gate_config(store)
        except Exception as exc:  # noqa: BLE001 -- fail closed: archive nothing
            log.warning(
                "pending_merges: config under %s could not be loaded (%s: %s); "
                "nothing archived",
                knowledge_root,
                type(exc).__name__,
                exc,
            )
            return 0
    if not _access.acts.edit_permitted("ingest-merges", edit, config=config, store=store):
        log.warning(
            "pending_merges: the recorded actor of the edits to %s may not approve; "
            "nothing archived",
            merges_path.name,
        )
        return 0
    archive_path = merges_path.parent / "_pending_merges_archive.md"
    iso_ts = now_iso()
    archived: list[str] = []
    archived_ids: list[str] = []

    def plan(text: str | None) -> str | None:
        # Recomputed from the file as it is on every attempt, so a block another
        # writer added (or resolved) between the read and the write is not lost.
        archived.clear()
        archived_ids.clear()
        if text is None:
            return None
        blocks = split_merge_blocks(text)
        remaining: list[str] = []
        for block_text in blocks:
            pm = parse_merge_block(block_text)
            if pm is None or not pm.resolved:
                remaining.append(block_text)
                continue
            archived.append(f"{block_text}\n\n**Archived**: {iso_ts}\n")
            archived_ids.append(pm.id)

        # Recompose the primary file from recognized blocks. Any leaked orphan
        # ``## From`` fragment that split_merge_blocks no longer treats as a block is
        # dropped here, draining the sidecar (issue athenaeum#394). Compact even when
        # nothing was archived this run, but only actually write when the bytes
        # would change, so a clean file is left untouched.
        primary_parts = ["# Pending Merges", *remaining]
        new_primary = "\n\n---\n\n".join(primary_parts) + "\n"
        if new_primary == text:
            return None
        if not archived:
            log.info(
                "pending_merges: compacted sidecar %s (%d -> %d bytes), "
                "no resolved blocks to archive",
                merges_path.name,
                len(text),
                len(new_primary),
            )
        return new_primary

    if not file_present(merges_path):
        return 0
    cas_rewrite(merges_path, plan)
    if not archived:
        return 0

    _prepend_archived(archive_path, "\n\n---\n\n".join(archived))
    withdraw_widen_questions_for_proposals(
        merges_path.parent / "_pending_questions.md", archived_ids, "was archived"
    )
    return len(archived)


@dataclass
class RetiredProposal:
    """One unresolved block the current suppression gate would now retire
    as STALE — never a block archived as satisfied instead (see
    :class:`SatisfiedProposal`)."""

    id: str
    merge_target_name: str
    n_sources: int
    confidence: float
    reason: str


@dataclass
class SatisfiedProposal:
    """One unresolved block archived as SATISFIED rather than stale (issue
    athenaeum#2522 AC2): every one of its sources had already been folded
    into THIS proposal's own ``merge_target_name`` by an unrelated merge, so
    the merge this proposal asked for has, in effect, already happened. A
    source folded into some OTHER page, or only some sources folded, is
    NOT satisfied — it stays on the ordinary :class:`RetiredProposal` stale
    path (see :func:`revalidate_pending_merges`'s own-target check).
    """

    id: str
    merge_target_name: str
    n_sources: int
    confidence: float
    folded_into: str


@dataclass
class RevalidationResult:
    """Outcome of :func:`revalidate_pending_merges`.

    ``retired`` lists the unresolved blocks the CURRENT gate would suppress
    as stale; ``satisfied`` lists ones archived instead as satisfied (issue
    athenaeum#2522 AC2). ``kept`` counts the blocks left in the primary file
    (unresolved-and-legal + resolved + unparseable — neither retired nor
    satisfied). ``applied`` is True only when the sweep wrote (either
    bucket).
    """

    retired: list[RetiredProposal]
    satisfied: list[SatisfiedProposal]
    kept: int
    applied: bool


@dataclass(frozen=True)
class _SourceStatus:
    """Classification of one ``**Sources**:`` entry at revalidation time
    (issue athenaeum#2522). Exactly one of three shapes:

    * ``missing=True`` — the source no longer names a readable page at all
      (deleted, renamed, or unreadable: ``OSError``/``UnicodeDecodeError``).
      Genuinely gone; possibly data loss.
    * ``missing=False, folded=True`` — the source's FILE is still there but
      is now a tombstone (``status: folded`` — issue athenaeum#716): present,
      not absent. ``folded_into`` names the slug/stem it was folded into
      when :func:`athenaeum.models.tombstone_target` can read it, else
      ``None`` for a malformed tombstone (fails open rather than raising,
      matching that function's own house style).
    * ``missing=False, folded=False`` — an ordinary, live page.

    These three were previously conflated into one ``bool`` ("missing") by
    :func:`revalidate_pending_merges` (issue athenaeum#2072). They are
    operator-meaningfully different: a fold usually means this proposal's
    sources already got absorbed somewhere — possibly into THIS proposal's
    own target, in which case the proposal is already satisfied — while a
    genuinely missing page may be data loss.
    """

    missing: bool
    folded: bool
    folded_into: str | None = None


def _classify_source(src: str, *, base: Path | None = None) -> _SourceStatus:
    """Classify *src* as live, missing, or folded (issue athenaeum#2522).

    Reuses the existing tombstone reader (:func:`athenaeum.models.is_tombstone`
    / :func:`athenaeum.models.tombstone_target`) rather than inventing a
    second way to detect a fold — see that pair's own docstrings for the
    fail-open malformed-tombstone handling this delegates to.

    ``base`` resolves a RELATIVE *src* the same way
    the same way a page read does (joined to ``base``;
    an absolute ``src`` is used as-is) — a source is not guaranteed to be
    stored as an absolute path (the module docstring's convention is the
    common case, not an enforced invariant), so resolving only against the
    process cwd would misclassify a legitimately relative, still-live
    source as missing.
    """
    path = Path(src).expanduser()
    if base is not None and not path.is_absolute():
        path = Path(base).expanduser() / path
    if not is_file(path):
        return _SourceStatus(missing=True, folded=False)
    try:
        text = read_file_text(path)
    except READ_ERRORS:
        return _SourceStatus(missing=True, folded=False)
    meta, _ = parse_frontmatter(text)
    if meta and is_tombstone(meta):
        return _SourceStatus(
            missing=False, folded=True, folded_into=tombstone_target(meta)
        )
    return _SourceStatus(missing=False, folded=False)


def _describe_source_staleness(
    folded_targets: list[str | None], missing_count: int, total: int
) -> str:
    """Compose :attr:`RetiredProposal.reason`, distinguishing a folded
    source from a genuinely missing one (issue athenaeum#2522 AC1).

    *folded_targets* holds the ``folded_into`` value of every FOLDED
    source (``None`` entries are malformed tombstones with no readable
    target). A single distinct, known fold target is named (``source
    folded into <target>: N of M``); more than one distinct target, or
    none known, reports the count only — naming one of several would
    mislead an operator into thinking there is a single answer. Missing
    and folded counts are reported side by side when both are present,
    preserving the pre-athenaeum#2522 ``"source page missing: N of M"``
    string verbatim for an all-missing, no-folds block.
    """
    parts: list[str] = []
    if folded_targets:
        distinct = {t for t in folded_targets if t is not None}
        if len(distinct) == 1:
            parts.append(
                f"source folded into {next(iter(distinct))}: "
                f"{len(folded_targets)} of {total}"
            )
        else:
            parts.append(f"source folded: {len(folded_targets)} of {total}")
    if missing_count:
        parts.append(f"source page missing: {missing_count} of {total}")
    return "; ".join(parts)


def _own_target_identity(own_target_path: Path) -> tuple[str | None, str | None]:
    """The (bare slug, own ``uid:``) pair identifying *own_target_path*,
    read from its own frontmatter (issue athenaeum#2522).

    Reuses :func:`identity_slug` — the SAME shared identity rule
    :func:`find_identity_pages`/:func:`resolve_target_page` already resolve
    a fold target by (issue athenaeum#1642) — rather than inventing a
    second slug/uid split. Returns ``(None, None)`` when the file can't be
    read/parsed, or its own identity can't be resolved (:func:`identity_slug`'s
    existing rules: a malformed/missing ``name:``, or a filename prefix
    that is not the page's own ``uid:``).
    """
    try:
        text = read_file_text(own_target_path)
    except READ_ERRORS:
        return None, None
    meta, _ = parse_frontmatter(text)
    slug = identity_slug(own_target_path, meta)
    uid = meta.get("uid") if isinstance(meta, dict) else None
    return slug, (str(uid).strip() if uid and str(uid).strip() else None)


def _folded_into_matches(
    folded_into: str | None, *, target_slug: str, own_uid: str | None
) -> bool:
    """Whether a tombstone's ``folded_into`` value names *target_slug*
    (issue athenaeum#2522).

    A fold stamps a tombstone's ``folded_into`` with the target's real
    filename STEM (:func:`athenaeum.merge_resolution._apply_fold_into_existing`'s docstring) — which
    is ``<uid>-<slug>`` for a uid-prefixed canonical, not the bare slug.
    Pre-athenaeum#2545 folds stamped the bare slug regardless, so a legacy
    tombstone's value and a uid-prefixed target's CURRENT stem can name
    the same page while differing in shape. Normalising BOTH sides down
    to the bare slug (stripping *only* the known-correct ``<own_uid>-``
    prefix, never an arbitrary one) before comparing by equality is what
    makes the two forms comparable — never by substring/``endswith``,
    which would also match an unrelated, longer slug (``sublime-default-rule``
    inside ``other-sublime-default-rule``) and misreport a live, distinct
    proposal as already satisfied.
    """
    if folded_into is None:
        return False
    normalized = folded_into
    if own_uid and folded_into.startswith(f"{own_uid}-"):
        normalized = folded_into[len(own_uid) + 1 :]
    return normalized == target_slug


def _require_queue_in_location(
    merges_path: Path, store: storage.StorageFacade, location: str | None
) -> None:
    """Refuse a queue that is not in *location* of *store* (athenaeum#3919)."""
    expected = location or storage.DEFAULT_ADAPTER_NAME
    try:
        found = storage.location_of(store, merges_path.parent, "wiki")
    except TypeError as exc:
        raise ValueError(
            f"the merge queue {str(merges_path)!r} does not belong to the store it was "
            f"given: {exc}"
        ) from exc
    if found != expected:
        raise ValueError(
            f"the merge queue {str(merges_path)!r} is in location {found!r} of the store, "
            f"not in {expected!r}"
        )


def revalidate_pending_merges(
    merges_path: Path,
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    config: dict[str, Any] | None = None,
    apply: bool = False,
    now: datetime | None = None,
    select: Callable[[PendingMerge, str], tuple[str, bool]] | None = None,
) -> RevalidationResult:
    """Re-validate EXISTING unresolved ``_pending_merges.md`` blocks against
    the CURRENT suppression gate and archive ones that now fail it (issue athenaeum#481).

    Issue athenaeum#2072: also retires a block when at least one of its
    ``**Sources**:`` entries no longer names a live page (see
    :func:`_classify_source` — deleted/renamed, or folded/tombstoned by a
    later run). This is a DISTINCT reason from the over-cluster gate below
    (``source page missing: N of M`` / ``source folded into <target>: N of
    M``, not the suppression-gate reason string), recorded and archived
    the same way. A name-collision-scan proposal (:mod:`athenaeum.name_collisions`)
    is the driving case — its canonical/source pages can be folded or
    retired by a LATER run before a human answers the original proposal —
    but the check applies to every proposal's sources, not just
    name-collision ones, since a dangling source is equally unreviewable
    regardless of origin.

    Issue athenaeum#2522: a deleted/renamed source and a FOLDED one used to be
    reported identically ("source page missing"), even though they mean
    different things to an operator — a fold usually means the sources
    were already absorbed somewhere, while a genuinely missing page may be
    data loss. :func:`_classify_source` now distinguishes the two, and
    :func:`_describe_source_staleness` composes a reason naming the fold
    target when every folded source shares one. Further: when EVERY source
    of an unresolved block is folded (none missing, none still live) and
    every one of them was folded into THIS proposal's OWN
    ``merge_target_name`` (resolved the same way :func:`resolve_target_page`
    resolves it at approve time), the merge this proposal asked for has, in
    effect, already happened — that block is archived as SATISFIED
    (:class:`SatisfiedProposal`, ``**Archived**:`` disposition, the same one
    :func:`ingest_resolved_merges` uses for a human-resolved block) rather
    than STALE (:class:`RetiredProposal`, ``**Retired**:`` disposition). A
    source folded into some OTHER page, or only SOME of a block's sources
    folded, does not qualify — it stays on the ordinary stale path.

    athenaeum#480 closed the write-path bypass, so no NEW degenerate over-cluster
    proposal can be appended. This is the complement: it retires entries that
    were queued BEFORE the athenaeum#400/#421 gate tightened — the class the pipeline
    would never propose today (the reported 1,711/1,746-source
    ``merge-workflow-pattern`` and 16-source ``contact-contacts-wiki``, and the
    font-name / year-range / hash-fragment over-clusters). Without it, a
    withdrawn-and-regrown queue simply re-accumulates that junk until a human
    does a manual purge.

    Non-destructive by construction:

    * A retired block is MOVED to ``_pending_merges_archive.md`` with the gate
      reason recorded — never deleted — so a surprising purge is auditable.
    * It writes NO ``refines:`` suppression on the source pages (the athenaeum#437
      trap). Retiring a stale proposal leaves the pair free to be re-proposed
      if a future, healthy pipeline would emit it — this is a queue-hygiene
      sweep, NOT a per-pair rejection and NOT a queue-clearing tool.
    * Genuine (non-suppressed) unresolved blocks, already-resolved blocks, and
      any block that fails to parse are left byte-for-byte untouched.

    Only the gate arms whose inputs survive in the STORED block are applied:
    the size cap (``n_sources`` = number of listed sources) and the
    resolver-confidence floor. The cohesion / complete-linkage arms need the
    clustering-time pairwise-similarity data that a block does not persist, so
    they stay at their permissive defaults — the sweep only ever retires what
    it can prove stale from the block alone. The size cap is exactly what the
    reported over-cluster evidence trips, so this covers the driving case.

    Dry-run by default (reports what WOULD be retired, writes nothing); pass
    ``apply=True`` to write. ``now`` is injectable for deterministic tests.

    ``store`` and ``location`` (athenaeum#3919): the store, and the location in it,
    whose wiki holds *merges_path*; the pages are read through them.

    ``select`` (athenaeum#4393) narrows the sweep: it is given each unresolved
    block and its text, and returns ``(text, archive)``. A block it does not
    choose is kept, as *text*; a chosen one is archived as it would be without it.

    Raises :class:`ValueError` when *merges_path* is not in that location: another
    wiki's pages would make every block look stale and retire it.
    """
    _require_queue_in_location(merges_path, store, location)
    result = RevalidationResult(retired=[], satisfied=[], kept=0, applied=False)
    if not file_present(merges_path):
        return result
    wiki_at = storage.Resolved(store, location)

    # The analysis reads the file and the pages it names; the write replaces only the
    # version that was analysed. A queue another writer changed meanwhile is analysed
    # again from its new text (bounded), never overwritten with a stale plan.
    for attempt in range(_CAS_ATTEMPTS):
        text, merges_version = read_text_versioned(merges_path)
        if text is None:
            return result
        blocks = split_merge_blocks(text)
        result = RevalidationResult(retired=[], satisfied=[], kept=0, applied=False)

        ts = now_iso(now)
        wiki_root = merges_path.parent
        # knowledge_root (wiki_root's parent) — the base a relative source
        # resolves against.
        knowledge_root = wiki_root.parent
        remaining: list[str] = []
        retired_blocks: list[str] = []
        satisfied_blocks: list[str] = []
        restamped = False

        for block_text in blocks:
            pm = parse_merge_block(block_text)
            # Only unresolved, parseable blocks are candidates. Everything else
            # (resolved, or unparseable) is preserved exactly.
            if pm is None or pm.resolved:
                remaining.append(block_text)
                continue
            if select is not None:
                new_text, chosen = select(pm, block_text)
                restamped = restamped or new_text != block_text
                block_text = new_text
                if not chosen:
                    remaining.append(block_text)
                    continue
            reason = _merge_proposal_suppression_reason(
                n_sources=len(pm.sources),
                confidence=pm.confidence,
                config=config,
            )
            if reason is None:
                statuses = [_classify_source(s, base=knowledge_root) for s in pm.sources]
                missing_count = sum(1 for st in statuses if st.missing)
                folded = [st for st in statuses if st.folded]

                # Issue athenaeum#2522 AC2: every source folded (none missing,
                # none still live) AND every one of them folded into THIS
                # proposal's OWN target -> the merge already happened in
                # effect. Resolve "own target" the same way approve-time does
                # (:func:`resolve_target_page`), then compare by NORMALISED
                # bare slug (:func:`_folded_into_matches`) rather than raw
                # filename-stem equality -- a legacy, pre-athenaeum#2545
                # tombstone's `folded_into` is a bare slug even when its target
                # is uid-prefixed, so comparing stems verbatim misses it. A
                # WRONG target (folded into some third page) or a PARTIAL fold
                # (some sources still live or missing) does not qualify and
                # falls through to the ordinary stale path below.
                if folded and len(folded) == len(pm.sources):
                    own_target_path = resolve_target_page(
                        pm.merge_target_name, wiki_at.store, location=wiki_at.location
                    )
                    if own_target_path is not None:
                        own_target_slug, own_target_uid = _own_target_identity(
                            own_target_path
                        )
                        if own_target_slug is not None and all(
                            _folded_into_matches(
                                st.folded_into,
                                target_slug=own_target_slug,
                                own_uid=own_target_uid,
                            )
                            for st in folded
                        ):
                            result.satisfied.append(
                                SatisfiedProposal(
                                    id=pm.id,
                                    merge_target_name=pm.merge_target_name,
                                    n_sources=len(pm.sources),
                                    confidence=pm.confidence,
                                    folded_into=own_target_path.stem,
                                )
                            )
                            satisfied_blocks.append(
                                block_text
                                + "\n\n"
                                + _archive_trailer(
                                    pm.sources,
                                    store=wiki_at.store,
                                    location=wiki_at.location,
                                    disposition="Archived",
                                    ts=ts,
                                    detail=(
                                        "satisfied: all sources already folded "
                                        f"into {own_target_path.stem!r}"
                                    ),
                                )
                            )
                            continue

                if missing_count or folded:
                    reason = _describe_source_staleness(
                        [st.folded_into for st in folded], missing_count, len(pm.sources)
                    )
            if reason is None:
                remaining.append(block_text)
                continue
            result.retired.append(
                RetiredProposal(
                    id=pm.id,
                    merge_target_name=pm.merge_target_name,
                    n_sources=len(pm.sources),
                    confidence=pm.confidence,
                    reason=reason,
                )
            )
            # Issue athenaeum#2514 AC2: record WHAT the sources contained at the
            # moment of the archive. Without it the archive is a ruling nobody
            # can tell has gone stale, so the proposers could only ever ignore
            # it -- which is exactly why a sweep that archived 17 proposals was
            # followed by a night that re-proposed every one of them.
            retired_blocks.append(
                block_text
                + "\n\n"
                + _archive_trailer(
                    pm.sources,
                    store=wiki_at.store,
                    location=wiki_at.location,
                    disposition="Retired",
                    ts=ts,
                    detail=f"gate: {reason}",
                )
            )

        result.kept = len(remaining)

        if not apply or not (retired_blocks or satisfied_blocks or restamped):
            return result

        # --- apply: rewrite primary (handled blocks removed) + append archive ---
        primary_parts = ["# Pending Merges", *remaining]
        new_primary = "\n\n---\n\n".join(primary_parts) + "\n"
        try:
            write_text(merges_path, new_primary, expect=merges_version)
        except ConflictError:
            if attempt == _CAS_ATTEMPTS - 1:
                raise
            continue
        break

    # Both dispositions land in the SAME archive file (retired first, then
    # satisfied -- an arbitrary but stable order); this sidecar was never
    # meant to fork into two files, only the block's own ``**Retired**:``
    # vs ``**Archived**:`` line distinguishes why it's there.
    archive_path = merges_path.parent / "_pending_merges_archive.md"
    if not (retired_blocks or satisfied_blocks):
        return result
    _prepend_archived(archive_path, "\n\n---\n\n".join([*retired_blocks, *satisfied_blocks]))

    if result.retired:
        withdraw_widen_questions_for_proposals(
            merges_path.parent / "_pending_questions.md",
            [r.id for r in result.retired],
            "was retired",
        )
    if result.satisfied:
        withdraw_widen_questions_for_proposals(
            merges_path.parent / "_pending_questions.md",
            [s.id for s in result.satisfied],
            "was archived as satisfied",
        )
    result.applied = True
    log.info(
        "pending_merges: revalidation retired %d stale and archived %d "
        "satisfied proposal(s) to %s (current suppression gate)",
        len(retired_blocks),
        len(satisfied_blocks),
        archive_path.name,
    )
    return result


def close_proposal_as_already_merged(
    merges_path: os.PathLike[str] | str,
    merge_id: str,
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    note: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Close an unresolved proposal whose sources ALL already resolve to one
    fold target (issue athenaeum#3541).

    The operator-answer counterpart of :func:`revalidate_pending_merges`'s
    automatic retirement: neither approving (it would fold a folded copy into
    another folded copy) nor rejecting (it would record a false never-merge
    ruling) is right for a proposal whose merge already happened. This makes no
    fold, tombstones nothing and writes no ``refines:`` suppression; the block
    moves to ``_pending_merges_archive.md`` with an ``**Archived**:`` trailer.

    Refuses (``ok: False``) unless EVERY source is a tombstone and they all
    resolve to the same page. Returns ``{"ok", "error_code", "message"}``.

    *store* (with *location*, when that is not the default wiki) is the store whose
    wiki holds *merges_path* (athenaeum#3919); the sources' fold targets and the
    archive trailer's digest are read through it.
    """
    merges_path = Path(merges_path)
    _refuse_foreign_store(store, merges_path)
    wiki_root = merges_path.parent
    knowledge_root = wiki_root.parent
    wiki_at = storage.Resolved(store, location)
    # The note lands inside a block-structured archive: one line, no rule markers.
    note = " ".join(note.split()).replace("---", "- - -")
    for attempt in range(_CAS_ATTEMPTS):
        text, merges_version = read_text_versioned(merges_path)
        if text is None:
            return {"ok": False, "error_code": "id_not_found", "message": "no pending merges"}
        blocks = split_merge_blocks(text)
        found: tuple[int, PendingMerge] | None = None
        for i, block_text in enumerate(blocks):
            pm = parse_merge_block(block_text)
            if pm is not None and pm.id == merge_id and not pm.resolved:
                found = (i, pm)
                break
        if found is None:
            return {
                "ok": False,
                "error_code": "id_not_found",
                "message": f"no unresolved pending merge with id {merge_id!r}",
            }
        idx, pm = found
        statuses = [_classify_source(src, base=knowledge_root) for src in pm.sources]
        keys: set[str] = set()
        for st in statuses:
            if not st.folded or st.folded_into is None:
                keys = set()
                break
            resolved = resolve_target_page(
                st.folded_into, wiki_at.store, location=wiki_at.location
            )
            keys.add(resolved.stem if resolved is not None else st.folded_into)
        if not statuses or len(keys) != 1:
            return {
                "ok": False,
                "error_code": "not_already_merged",
                "message": (
                    "already-merged needs every source to be folded into one "
                    "and the same page; use approve or reject instead"
                ),
            }
        target = next(iter(keys))
        trailer = _archive_trailer(
            pm.sources,
            store=wiki_at.store,
            location=wiki_at.location,
            disposition="Archived",
            ts=now_iso(now),
            detail=(
                f"already merged: all sources already folded into {target!r}"
                + (f" ({note})" if note else "")
            ),
        )
        archived_block = blocks[idx] + "\n\n" + trailer
        remaining = [b for j, b in enumerate(blocks) if j != idx]
        try:
            write_text(
                merges_path,
                "\n\n---\n\n".join(["# Pending Merges", *remaining]) + "\n",
                expect=merges_version,
            )
        except ConflictError:
            if attempt == _CAS_ATTEMPTS - 1:
                raise
            continue
        break
    _prepend_archived(wiki_root / "_pending_merges_archive.md", archived_block)
    withdraw_widen_questions_for_proposals(
        wiki_root / "_pending_questions.md", [merge_id], "was closed as already merged"
    )
    return {
        "ok": True,
        "error_code": None,
        "message": f"closed as already merged into {target!r}; no fold, no ruling recorded",
    }


@dataclass
class WithdrawnMergeProposal:
    """One unresolved ``_pending_merges.md`` block withdrawn because it
    references a page a caller is retiring (issue athenaeum#1625)."""

    id: str
    merge_target_name: str
    reason: str


@dataclass
class WithdrawalResult:
    """Outcome of :func:`withdraw_pending_merges_for_retired_pages`."""

    withdrawn: list[WithdrawnMergeProposal]
    kept: int
    applied: bool


def withdraw_pending_merges_for_retired_pages(
    merges_path: Path,
    retired_pages: list[Path],
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    reason: str,
    apply: bool = False,
    now: datetime | None = None,
) -> WithdrawalResult:
    """Withdraw/archive every unresolved block whose sources or target
    reference a page in *retired_pages* (issue athenaeum#1625, generic
    wiki-page retirement command).

    Mirrors :func:`revalidate_pending_merges`'s dry-run-by-default /
    ``apply=True`` split and its non-destructive "move to
    ``_pending_merges_archive.md``, never delete" discipline — see that
    function's docstring for why. The only difference is WHAT makes a
    block a candidate: here it is "references a page this run is
    retiring", not "fails the current merge-suppression gate".

    A block is withdrawn when either:

    - one of its ``**Sources**:`` entries names a retired page (matched by
      filename, since a source may be recorded as an absolute or a
      relative path), or
    - its merge target's slug (:func:`athenaeum.models.slugify` of
      ``merge_target_name``) equals a retired page's filename stem — i.e.
      the proposal would fold/create INTO a page that is being retired.

    Already-resolved blocks and unparseable blocks are left byte-for-byte
    untouched, same as :func:`revalidate_pending_merges`. Dry-run by
    default (reports what WOULD be withdrawn, writes nothing); pass
    ``apply=True`` to write.

    *store* (with *location*, when that is not the default wiki) is the store whose
    wiki holds *merges_path* (athenaeum#3919). The archive trailer's source digest
    reads the pages through it.
    """
    _refuse_foreign_store(store, merges_path)
    result = WithdrawalResult(withdrawn=[], kept=0, applied=False)
    if not file_present(merges_path):
        return result

    retired_names = {p.name for p in retired_pages}
    retired_stems = {p.stem for p in retired_pages}

    # The analysis reads the file; the write replaces only the version that was
    # analysed. A queue another writer changed meanwhile is analysed again from its
    # new text (bounded), never overwritten with a stale plan.
    for attempt in range(_CAS_ATTEMPTS):
        text, merges_version = read_text_versioned(merges_path)
        if text is None:
            return result
        blocks = split_merge_blocks(text)
        result = WithdrawalResult(withdrawn=[], kept=0, applied=False)

        ts = now_iso(now)
        remaining: list[str] = []
        withdrawn_blocks: list[str] = []

        for block_text in blocks:
            pm = parse_merge_block(block_text)
            if pm is None or pm.resolved:
                remaining.append(block_text)
                continue

            hit_source = next(
                (s for s in pm.sources if Path(s).name in retired_names), None
            )
            target_retired = slugify(pm.merge_target_name) in retired_stems

            if hit_source is None and not target_retired:
                remaining.append(block_text)
                continue

            if target_retired:
                why = f"target page {slugify(pm.merge_target_name)!r} was retired"
            else:
                assert hit_source is not None  # the `continue` above ruled out both-None
                why = f"source {Path(hit_source).name!r} was retired"
            full_reason = f"{why}: {reason}" if reason else why

            result.withdrawn.append(
                WithdrawnMergeProposal(
                    id=pm.id, merge_target_name=pm.merge_target_name, reason=full_reason
                )
            )
            # Issue athenaeum#2514 review: digest-stamped like every other
            # archive writer. A retired page is usually gone for good, so the
            # digest will keep matching and this archive will keep binding --
            # which is the right outcome. But "usually" is not "always": a page
            # restored from the retirement is a genuine source change, and that
            # should make the proposal askable again rather than leave it
            # suppressed by an archive nobody can disprove.
            withdrawn_blocks.append(
                block_text
                + "\n\n"
                + _archive_trailer(
                    pm.sources,
                    store=store,
                    location=location,
                    disposition="Retired",
                    ts=ts,
                    detail=full_reason,
                )
            )

        result.kept = len(remaining)

        if not apply or not withdrawn_blocks:
            return result

        # --- apply: rewrite primary (withdrawn blocks removed) + append archive,
        # mirroring `revalidate_pending_merges`'s file-writing shape exactly.
        primary_parts = ["# Pending Merges", *remaining]
        new_primary = "\n\n---\n\n".join(primary_parts) + "\n"
        try:
            write_text(merges_path, new_primary, expect=merges_version)
        except ConflictError:
            if attempt == _CAS_ATTEMPTS - 1:
                raise
            continue
        break

    archive_path = merges_path.parent / "_pending_merges_archive.md"
    _prepend_archived(archive_path, "\n\n---\n\n".join(withdrawn_blocks))

    withdraw_widen_questions_for_proposals(
        merges_path.parent / "_pending_questions.md",
        [w.id for w in result.withdrawn],
        "was withdrawn",
    )
    result.applied = True
    log.info(
        "pending_merges: withdrew %d proposal(s) referencing a retired page to %s",
        len(withdrawn_blocks),
        archive_path.name,
    )
    return result
