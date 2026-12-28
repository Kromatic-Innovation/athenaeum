# SPDX-License-Identifier: Apache-2.0
"""Pending-merge proposal sidecar (issue athenaeum#169, Lane 3) — L4 domain/pipeline.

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

SCC membership (L4 domain/pipeline). This module is imported at top level by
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
   :func:`resolve_merge` ("approve") via the MCP tool, OR
2. Calling :func:`resolve_merge` ("reject") with a note. Rejection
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
import functools
import hashlib
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal, ParamSpec, cast

from athenaeum import storage
from athenaeum.answers import (
    answer_body,
    parse_pending_questions,
    raise_pending_question,
    resolve_by_id,
)
from athenaeum.clock import now_iso
from athenaeum.comparator import CoordinateWidenImpossible, _widen_dimension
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
from athenaeum.merge_type_gate import _merge_proposal_suppression_reason
from athenaeum.models import (
    UnreadableFrontmatterError,
    alias_key,
    aliases_of,
    has_stacked_frontmatter,
    has_unreadable_frontmatter,
    is_tombstone,
    parse_frontmatter,
    render_frontmatter,
    slugify,
    stamp_tombstone,
    tombstone_target,
)
from athenaeum.page_relations import RelationError, set_relation

# Issue athenaeum#716 (lane 716-B): reuse the ALREADY-EXISTING coordinate
# widening primitive rather than writing a second one (comparator.py's own
# docstring, athenaeum#715 AC9). `comparator` and `pending_merges` are both
# declared L4 (tests/fixtures/layer_declarations.py) -- a same-layer import
# is not an upward edge (test_layer_boundary.py only forbids importer_layer
# < imported_layer), and comparator.py never imports pending_merges (or
# anything that transitively does), so this introduces no cycle either --
# see tests/test_import_graph_acyclic.py, which this change keeps green.
from athenaeum.pass_memo import kept, latest, reading
from athenaeum.provenance import record_merge_provenance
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
    HistoryError,
    local,
    refuse_read_only_write,
)
from athenaeum.store_boundary import (
    CrossStoreMergeError,
    assert_same_surface,
    extra_surface_roots,
    locator_for,
)
from athenaeum.tombstone_sources import sources_are_settled, tombstoned_sources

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
_READ_ERRORS = (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError)

#: Attempts a compare-and-swap rewrite makes (each re-plans against a fresh read)
#: before the conflict is raised to the caller.
_CAS_ATTEMPTS = 5


def _universal_newlines(text: str) -> str:
    """Text mode's newline translation (``\\r\\n`` and ``\\r`` become ``\\n``)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _door(path: Path) -> tuple[Any, str]:
    """``(door, name)`` for the file at *path*: ``pages`` for a page, else ``files``."""
    target = Path(path)
    view = storage.dir_view(target.parent)
    name = target.name
    if name.endswith(".md") and not name.startswith(("_", ".")):
        return view.pages, name
    return view.files, name


def _read_text_versioned(path: Path) -> tuple[str | None, str | None]:
    """``(text, version)`` of the file at *path*; ``(None, None)`` when there is none.

    The version is taken before the bytes are read, so a write that passes it as
    ``expect=`` never replaces a file that changed in between.
    """
    door, name = _door(path)
    meta = door.meta(name)
    if meta is None:
        return None, None
    data = door.read(name)
    if data is None:
        return None, None
    return _universal_newlines(data.decode("utf-8")), meta.version


def _read_text(path: Path) -> str:
    """``path.read_text(encoding="utf-8")`` through the seam (``FileNotFoundError`` if absent)."""
    door, name = _door(path)
    data = door.read(name)
    if data is None:
        raise FileNotFoundError(2, "No such file or directory", str(path))
    return _universal_newlines(data.decode("utf-8"))


def _read_bytes(path: Path) -> bytes:
    """``path.read_bytes()`` through the seam (``FileNotFoundError`` if absent)."""
    door, name = _door(path)
    data = door.read(name)
    if data is None:
        raise FileNotFoundError(2, "No such file or directory", str(path))
    return data


def _file_present(path: Path) -> bool:
    """Whether a file exists at *path* (store content: the queue sidecars)."""
    door, name = _door(path)
    return door.meta(name) is not None


def _is_file(path: Path) -> bool:
    """Whether *path* is a regular file, following symlinks."""
    return local.probe(path).is_file


def _resolved(path: Path) -> Path:
    """*path* made absolute with symlinks followed (it need not exist)."""
    return local.probe(path).resolved


def _write_text(path: Path, text: str, *, expect: Any = ANY) -> str:
    """Write *text* to *path* atomically and return the new version.

    Replaces only *expect*'s version when one is named. Parents are created.
    """
    door, name = _door(path)
    storage.refuse_if_moved(path)
    return door.put(name, text.encode("utf-8"), expect=expect)


def _cas_rewrite(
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
            text, version = _read_text_versioned(path)
        except _READ_ERRORS:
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
                _write_text(path, new, expect=version)
        except ConflictError:
            if attempt == _CAS_ATTEMPTS - 1:
                raise
            continue
        return new
    raise AssertionError("unreachable")  # pragma: no cover


def _write_or_replan(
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
        _write_text(path, new_text, expect=version)
    except ConflictError:
        pass
    else:
        return True
    return _cas_rewrite(path, lambda text: None if text is None else replan(text)) is not None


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

    _cas_rewrite(archive_path, rewrite)


def _list_files(view: storage.DirView, *, recursive: bool = True) -> list[Path]:
    """Regular files under *view*'s root as paths, sorted as :meth:`Path.rglob` results sort."""
    root = view.root
    metas = view.files.list("", recursive=recursive)
    return sorted(Path(root) / meta.key.name for meta in metas)


# Same overall grammar as :data:`athenaeum.resolutions._WIKILINK_RE`
# (Obsidian-style ``[[slug]]`` / ``[[slug|alias]]``) but with the optional
# ``|alias`` suffix captured as its own group (group 2, including the
# leading ``|``) so a rewrite can repoint the target (group 1) while
# preserving the rendered alias text verbatim. Kept as a SEPARATE pattern
# object rather than adding a capturing group to the shared one — that
# regex is a public module attribute other code may already rely on
# matching group(1) as "the whole match's only group".
_WIKILINK_REWRITE_RE = re.compile(r"\[\[([^\[\]|\n]+?)(\|[^\[\]\n]*)?\]\]")


# Header grammar — ``## [ISO-DATE] Merge: "{name}"``.
_HEADER_RE = re.compile(
    r"^## \[(?P<date>[^\]]+)\] Merge: \"" r"(?P<target>(?:[^\"\\]|\\.)*)" r"\"$"
)
_CHECKBOX_RE = re.compile(r"^- \[(?P<state>[ xX])\]\s*(?P<question>.*)$")


def _scan_fence_state(line: str, fence_len: int) -> int:
    """Return the updated open-fence backtick-length after ``line``.

    ``fence_len`` is the backtick count of the currently open
    ```markdown fence, or ``0`` when no fence is open. Used identically
    by :func:`_split_blocks` and :func:`_parse_block` so a Draft body's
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
    # path (:func:`resolve_merge` called with ``auto_applied=True``) rather
    # than by a human. Only ever set on an already-resolved (``approve``)
    # block — see ``_rewrite_block_resolved``'s ``**Auto-applied**:`` line,
    # the human-readable twin of the provenance ledger's ``auto_applied``
    # field (:func:`athenaeum.provenance.build_merge_provenance_record`).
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
    # :func:`_rewrite_block_resolved` at the moment the checkbox flips —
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
#: gate below (issue athenaeum#2069) can recognize a name-collision-scan
#: proposal without re-deriving the exact string in two places.
NAME_COLLISION_RATIONALE_PREFIX = "athenaeum#1170 nightly name-collision scan"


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
    if not _file_present(pending_path):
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
        if "(proposal " in pq.description and proposal_marker not in pq.description:
            # Names a DIFFERENT proposal's fold -- not this one's to resolve.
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
    :func:`classify_write_kind` and :func:`resolve_merge`'s approve-time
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
        meta, _ = parse_frontmatter(_read_text(path))
    except _READ_ERRORS:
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
            listed = _list_files(open_view())
        except _READ_ERRORS:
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
        if _is_file(bare) and not _is_tombstone_file(bare):
            found.append(bare)
        try:
            candidates = [
                p
                for p in _list_files(open_view(), recursive=False)
                if fnmatch.fnmatchcase(p.name, candidate_pattern)
            ]
        except _READ_ERRORS:
            candidates = []
    for fpath in candidates:
        if fpath.name.startswith("_"):
            continue
        try:
            f_text = _read_text(fpath)
        except _READ_ERRORS:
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
    exactly what :func:`classify_write_kind` / :func:`resolve_merge` did before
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
    :func:`resolve_target_page` / :func:`resolve_merge` silently take the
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
    other_resolved = {_resolved(p) for p in other_paths}
    canonical_resolved = _resolved(canonical_path)
    return [
        fpath.name
        for fpath in find_identity_pages(merge_target_name, store, location=location)
        if _resolved(fpath) != canonical_resolved and _resolved(fpath) not in other_resolved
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
    source_resolved = {_resolved(p) for p in source_paths}
    colliding = [
        fpath.name
        for fpath in find_identity_pages(merge_target_name, store, location=location)
        if _resolved(fpath) in source_resolved
    ]
    if not colliding:
        return merge_target_name, []
    stem = canonical_path.stem
    key = merge_target_name if slugify(stem) == slugify(merge_target_name) else stem
    target = resolve_target_page(key, store, location=location)
    if target is None or _resolved(target) != _resolved(canonical_path):
        return None, colliding
    return key, colliding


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
        return _resolved(p if p.is_absolute() else root / p)

    source_resolved = [_abs(s) for s in sources]
    target = _resolved(resolved_target)
    if target == source_resolved[0] or target not in source_resolved[1:]:
        return False
    owners = {
        _resolved(p) for p in find_identity_pages(merge_target_name, store, location=location)
    }
    return sum(1 for s in set(source_resolved) if s in owners) >= 2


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
            text = _read_text(p)
        except _READ_ERRORS:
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
    (proposal time) and :func:`resolve_merge` (approve time), so the two can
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
    if bare is not None and _is_file(bare) and _is_tombstone_file(bare):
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
    check MUST mirror :func:`resolve_merge`'s approve-time target resolution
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


def _make_id(sources: list[str], target_name: str) -> str:
    """Stable id derived from source paths + merge target name.

    Stability contract: id stable across rationale/draft edits; changes
    when the source set or target name changes.
    """
    key = "\n".join(sorted(sources)) + "\n" + target_name.strip()
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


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
) -> str:
    """Render one pending-merge block as markdown.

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


def _split_blocks(text: str) -> list[str]:
    """:func:`_split_blocks_text`, done once per text within an answer pass."""
    return list(latest("merge blocks", text, lambda: _split_blocks_text(text)))


def _split_blocks_text(text: str) -> list[str]:
    """Split ``_pending_merges.md`` text into per-merge blocks.

    A block's ``**Draft**:`` field is a fenced ```` ```markdown ... ``` ````
    section whose CONTENTS may legitimately contain bare ``---`` lines
    (YAML frontmatter), ``## `` subheadings, or a nested fenced snippet
    (see the module docstring). While inside that fence, lines are never
    treated as block/paragraph delimiters — they are always appended as
    content. Fence tracking is shared with :func:`_parse_block` via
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
    source: str, *, store: storage.StorageFacade, location: str | None = None
) -> Path | None:
    """The live file *source* names, or ``None`` when it names none.

    A stored source is normally an absolute path captured when the proposal
    was written, so a moved checkout invalidates it; the page's FILENAME
    under *wiki_root* is therefore tried as well -- the same basename-keyed
    fallback :func:`athenaeum.prior_rulings.source_key` relies on, and for
    the same reason (the wiki is flat, so the basename is the stable
    identity). A relative source is resolved against *wiki_root* too, which
    :func:`_classify_source` already documents as a real stored shape.
    """
    wiki_path = store.directory("wiki", location=location)
    direct = Path(source).expanduser()
    if not direct.is_absolute():
        direct = Path(wiki_path).expanduser() / direct
    if _is_file(direct):
        return direct
    candidate = Path(wiki_path).expanduser() / Path(source).name
    if _is_file(candidate):
        return candidate
    # athenaeum#2619: a page on an extra surface is part of the same lookup space.
    for extra in extra_surface_roots(store, location=location):
        rel = extra / Path(source)
        if not Path(source).is_absolute() and _is_file(rel):
            return rel
        try:
            found = [p for p in _list_files(storage.dir_view(extra)) if p.name == Path(source).name]
        except _READ_ERRORS:
            found = []
        if found:
            return found[0]
    return None


def source_content_digest(
    sources: Iterable[str],
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    page_digests: dict[Path, str] | None = None,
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
    """
    parts: list[bytes] = []
    for source in sorted(set(sources), key=lambda s: Path(s).name):
        path = resolve_source_path(source, store=store, location=location)
        digest = page_digests.get(path) if page_digests is not None and path else None
        if digest is None:
            data = b""
            if path is not None:
                try:
                    data = _read_bytes(path)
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
    :func:`_parse_block` reads ``**Retired**:`` and ``**Archived**:``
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


def _parse_block(block_text: str) -> PendingMerge | None:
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
        m = _CHECKBOX_RE.match(lines[idx])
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
        id=_make_id(sources, target_name),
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
    blocks = _split_blocks(text)
    parsed = latest("merges", text, lambda: {b: _parse_block(b) for b in blocks})
    return [pm for b in blocks if (pm := parsed[b]) is not None]


def unparsed_pending_merge_block_count(text: str) -> int:
    """How many blocks in *text* :func:`parse_pending_merges_text` would skip.

    A skipped block (malformed header, no checkbox) is silently absent from the
    parsed list, so a caller that rewrites the file from the parsed list would
    delete it. The record merge uses this count to refuse that.
    """
    return sum(1 for b in _split_blocks(text) if _parse_block(b) is None)


def render_pending_merges(merges: Sequence[PendingMerge]) -> str:
    """Render *merges* as the text of a ``_pending_merges.md``.

    Each block is its parsed ``raw_block`` verbatim, under the ``# Pending
    Merges`` header and joined with the ``---`` separator every writer in this
    module uses, so a parse then render round-trips a block byte for byte.
    """
    return "\n\n---\n\n".join(["# Pending Merges", *(m.raw_block for m in merges)]) + "\n"


def parse_pending_merges(merges_path: Path) -> list[PendingMerge]:
    """Parse ``_pending_merges.md`` into :class:`PendingMerge` objects."""
    if not _file_present(merges_path):
        return []
    with reading(str(merges_path)):
        return parse_pending_merges_text(_read_text(merges_path))


#: The step that re-audits one page before a proposal naming it is written
#: (athenaeum#3333). Called with the arguments ``audit_on_touch`` takes, and
#: returns its verdict, or ``None`` when it skipped the page.
AuditStep = Callable[..., Any]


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
    not), nothing is appended.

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
    root :func:`resolve_merge` resolves the approve-time target path against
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
    :func:`_apply_fold_into_existing` step 1 writes the draft over the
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
    )
    block_id = _make_id(sources, merge_target_name)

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

    _cas_rewrite(merges_path, append_block)
    if already_present:
        log.info("pending_merges: id %s already present; skipping", block_id)
    return block


def _replace_open_block(text: str, block_id: str, block: str) -> str | None:
    """*text* with the open name-collision block *block_id* replaced by *block*.

    ``None`` when there is nothing to replace: no open block the scan wrote and
    nobody edited, or it already says the same thing.
    """
    from athenaeum.merge_drop_guard import may_replace

    new = _parse_block(block)
    blocks = _split_blocks(text)
    for index, old_block in enumerate(blocks):
        old = _parse_block(old_block)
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
            text, version = _read_text_versioned(path)
        except _READ_ERRORS:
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

            _write_or_replan(path, render_frontmatter(meta) + "\n" + body, version, restamp)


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
) -> list[dict]:
    """Return unresolved merges as MCP-friendly dicts.

    Issue athenaeum#431 (read-path defense-in-depth, complementing the athenaeum#400 write-path
    ``max_merge_sources`` suppression): a single oversized pending merge — the
    withdrawn runaway that prompted this issue had a ~878 KB draft body — blew
    out the payload of every ``list_pending_merges`` call because
    ``draft_merged_body`` was returned in full, unbounded. By default this
    truncates ``draft_merged_body`` to
    :func:`athenaeum.config.resolve_merge_body_preview_chars` (env > yaml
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
    from athenaeum.config import resolve_merge_body_preview_chars

    preview_chars = resolve_merge_body_preview_chars(config)
    out = []
    for pm in parse_pending_merges(merges_path):
        if pm.resolved:
            continue
        full = pm.draft_merged_body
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
            m = _CHECKBOX_RE.match(line)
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
    if not _is_file(source_path):
        log.warning("pending_merges: source file missing: %s", source_path)
        return False
    try:
        text, version = _read_text_versioned(source_path)
    except _READ_ERRORS:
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
    return _write_or_replan(source_path, new_text, version, declare)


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


def _rewrite_inbound_wikilinks(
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
        skip_resolved = _resolved(skip) if skip is not None else None
    except OSError:
        skip_resolved = skip
    for path in [
        p
        for p in _list_files(storage.dir_view(wiki_root), recursive=False)
        if fnmatch.fnmatchcase(p.name, "*.md")
    ]:
        if path.name.startswith("_"):
            continue
        if skip is not None:
            try:
                if _resolved(path) == skip_resolved:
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

        if _cas_rewrite(path, _rewrite, skip_unreadable=True, redact=redact) is not None:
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


def _add_aliases_to_frontmatter(meta: dict, new_aliases: list[str]) -> dict:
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


def _add_merge_rejected_with_to_frontmatter(meta: dict, new_entries: list[str]) -> dict:
    """Return ``meta`` with ``new_entries`` unioned into ``merge_rejected_with:``.

    Issue athenaeum#2546 ("carried through folds"): the sibling of
    :func:`_add_aliases_to_frontmatter` for the OTHER field a fold must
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


def _same_file(a: Path, b: Path) -> bool:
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
# coordinate by folding :func:`athenaeum.comparator._widen_dimension` (the
# EXISTING primitive, athenaeum#715 AC9 — reused here rather than
# reimplemented) across however many metas are involved;
# :func:`_write_coordinate` is its write-side mirror, round-tripping a
# widened value back into the frontmatter key(s) :func:`athenaeum.dimensions
# .coordinate_value` reads it from; :func:`_coordinate_is_at_least_as_wide`
# is the narrowing-invariant predicate itself, called from
# :func:`_apply_fold_into_existing` as a hard refusal (never a later repair)
# per the issue's "silent scope collapse is a fold bug by definition".


def _write_coordinate(meta: dict[str, Any], dimension: Dimension, value: Any) -> None:
    """Write *value* (the shape :func:`_widen_dimension` returns) back into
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


def _widen_over_metas(dimension: Dimension, metas: list[dict[str, Any]]) -> Any:
    """Fold :func:`_widen_dimension` across *metas* in order.

    Returns the single widest coordinate covering all of them, in the same
    shape :func:`_widen_dimension` itself returns (an ``(from, until)``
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
        value = _widen_dimension(dimension, acc, meta)
        acc = {}
        _write_coordinate(acc, dimension, value)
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
    :func:`_widen_dimension`'s own treatment of a missing side (the other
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
        # _widen_dimension's own UNIVERSAL_MARKER short-circuit, so a
        # widen that substituted this value always passes its own
        # narrowing check back.
        return True
    if dimension.kind == DimensionKind.HIERARCHY:
        wide_parts = str(raw_wide).strip().lower().split("/")
        narrow_parts = str(raw_narrow).strip().lower().split("/")
        # "wide" is at least as wide as "narrow" iff wide is a prefix of (or
        # equal to) narrow -- the same ancestor-prefix test
        # _widen_dimension's own HIERARCHY branch relies on.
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
    :func:`parsed_coordinate` / :func:`_write_coordinate`, the same pair the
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
            _write_coordinate(prior_meta, dimension, value)
            filled[dimension.name] = value
            break
    return filled


#: Phrase every ``fold_widen_impossible`` question carries (issue
#: athenaeum#2069), shared by the raiser, the stale-question withdrawal and the
#: answer read-back (issue athenaeum#2115) so the three cannot drift.
_WIDEN_QUESTION_PHRASE = "cannot auto-widen its"


def _widen_questions_for(
    pending_path: Path, proposal_id: str, dimension_name: str | None = None
) -> list[Any]:
    """Every block in *pending_path* that is a widen question raised for
    *proposal_id* (optionally narrowed to one dimension). The proposal id is
    matched on the ``(proposal <id>)`` text the raiser writes into the
    block's description, because one canonical can be the target of several
    proposals and ``entity`` alone cannot tell them apart."""
    if not _file_present(pending_path):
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
        and f"(proposal {proposal_id})" in pq.description
        and marker in pq.question
    ]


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
        for pq in _widen_questions_for(path, proposal_id, dimension_name):
            if not pq.answered:
                continue
            first_line = next(
                (ln for ln in answer_body(pq).splitlines() if ln.strip()), ""
            )
            value = match_widen_candidate(first_line, candidates)
            if value is not None:
                found = (value, pq.id)
    return found


def _withdraw_widen_questions_for_proposals(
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
        for pq in _widen_questions_for(pending_path, proposal_id):
            if pq.answered:
                continue
            resolve_by_id(
                pending_path,
                pq.id,
                f"Superseded (athenaeum#2115): proposal {proposal_id} {outcome}; "
                "this question no longer needs an answer.",
            )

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
        read_prior, prior_target_version = _read_text_versioned(target_path)
        prior_target_text = "" if read_prior is None else read_prior
    except _READ_ERRORS:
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
    # only by step 5's ``_same_file`` defense-in-depth guard), into
    # ``folded_slugs`` as a self-alias, and into the wikilink rewrite, which
    # would have repointed real inbound ``[[<uid>-<slug>]]`` links at a slug
    # no file owns. Both tests are kept: the slug one is still the primary
    # guard for a bare-slug target, and it is the only one that works for a
    # source path that no longer exists on disk.
    def _is_canonical(src: str) -> bool:
        return slugify(Path(src).stem) == target_slug or _same_file(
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
            read_text, source_versions[src] = _read_text_versioned(src_path)
        except _READ_ERRORS:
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
        # -- this module cannot import :mod:`athenaeum.prior_rulings`
        # itself (that module already imports `parse_pending_merges`/
        # `source_content_digest` FROM here; importing it back would be a
        # 2-node cycle `tests/test_import_graph_acyclic.py` forbids). Every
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
    # every separator dimension (reusing `_widen_dimension`, never a second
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
                        for pq in _widen_questions_for(pending_path, pm.id, dimension.name)
                    ):
                        raise_pending_question(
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
                # construction (that is WHY `_widen_dimension` raised), so
                # the narrowing-invariant loop below correctly refuses with
                # `fold_narrows_coordinate`, exactly as before athenaeum#2069.
                widened_value = exc.value_a
        current_value = (
            parsed_coordinate(dimension, draft_meta)
            if dimension.kind == DimensionKind.INTERVAL
            else coordinate_value(dimension, draft_meta)
        )
        if widened_value != current_value:
            _write_coordinate(widened_draft_meta, dimension, widened_value)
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
        if _same_file(src_file, target_path) or not _is_file(src_file):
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
    if folded_sources and _is_file(target_path):
        try:
            canonical_pre_fold_undo = _stash_fold_source(store, target_path, cache_dir)
        except FoldBodyUndoError as exc:
            return {
                "ok": False,
                "error_code": "fold_undo_unwritable",
                "message": f"{exc}. Refusing to fold. Nothing was written.",
                "resolved_block": None,
            }

    repo_root_resolved = _resolved(repo_root)
    snapshot_rel_paths: list[str] = []
    for p in (target_path, *[Path(s) for s in folded_sources]):
        try:
            snapshot_rel_paths.append(str(_resolved(p).relative_to(repo_root_resolved)))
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
    prior_target_bytes = None if prior_target_version is None else _read_bytes(target_path)

    # Step 1 — write the merged (coordinate-widened) draft body to the
    # canonical target.
    # The write replaces only the version the aliases above were read from: a page
    # edited since is not overwritten with a draft built on its older text. This
    # is the first mutation of the fold, so refusing here changes nothing.
    try:
        step_one_version = _write_text(
            target_path,
            effective_draft_body,
            expect=ANY if prior_target_version is None else prior_target_version,
        )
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
        carried_meta = _add_aliases_to_frontmatter(
            current_meta, list(prior_aliases_list)
        )
        # Issue athenaeum#2071: a folded source's differing opaque-identifier
        # value (``identity_aliases``, collected in the widen loop above) goes
        # into the SAME ``aliases:`` frontmatter list as a folded source's
        # name slug — the existing alias mechanism, reused rather than a new
        # frontmatter key, so an inbound reference by either the page's name
        # or its superseded subject id still resolves to the canonical.
        merged_meta = _add_aliases_to_frontmatter(carried_meta, granted_aliases)
        # Issue athenaeum#2546 AC2 ("carried through folds"): the canonical
        # keeps its OWN merge_rejected_with (read from prior_meta -- the draft
        # body just overwritten into target_path in step 1 may carry none at
        # all), and any merge_rejected_with a folded-away source held is
        # merged into it too. Self-references are stripped (above): an entry
        # naming the canonical itself, or naming one of THIS SAME fold's other
        # sources, is moot the instant both land on the one surviving page --
        # a page cannot be recorded as rejecting a merge with itself.
        merged_meta = _add_merge_rejected_with_to_frontmatter(merged_meta, carried_rejections)
        if merged_meta != current_meta:
            return render_frontmatter(merged_meta) + current_body
        return current_text

    try:
        target_text, target_version = _read_text_versioned(target_path)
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

            _write_or_replan(target_path, final_target_text, target_version, _replan_aliases)
    except UnreadableFrontmatterError as exc:
        # athenaeum#4151: the page as stored cannot take the aliases. Put the
        # canonical back, unless someone else has edited it since step 1. Compared by
        # the version step 1's write returned, never by a re-read of the page.
        restored = False
        if prior_target_bytes is not None:
            door, name = _door(target_path)
            try:
                door.put(name, prior_target_bytes, expect=step_one_version)
                restored = True
            except ConflictError:
                pass
        return {
            "ok": False,
            "error_code": "fold_unreadable_frontmatter",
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
    stored_target_text, _ = _read_text_versioned(target_path)
    canonical_content_hash = content_hash(
        final_target_text if stored_target_text is None else stored_target_text
    )
    canonical_aliases = aliases_of(parse_frontmatter(final_target_text)[0])

    # Step 4 — rewrite inbound wikilinks pointing at any folded slug.
    # ``touched`` collects the exact sibling paths modified (a-priori
    # unknown — could be any page under ``wiki_root``) so Commit B below
    # can scope its pathspec to them instead of guessing (issue athenaeum#947).
    # ``link_details`` collects the per-link (path, from_slug, to_slug) the
    # merge-provenance ledger needs to be reversal-sufficient (issue athenaeum#716).
    rewritten_touched: list[Path] = []
    link_details: list[dict[str, str]] = []
    links_rewritten = _rewrite_inbound_wikilinks(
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
            if _same_file(src_path, target_path):
                continue
            if not _is_file(src_path):
                continue
            try:
                rel_src = str(_resolved(src_path).relative_to(repo_root_resolved))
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

            _write_or_replan(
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
            [str(_resolved(target_path).relative_to(repo_root_resolved))]
            + [
                str(_resolved(p).relative_to(repo_root_resolved))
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
    _withdraw_widen_questions_for_proposals(
        wiki_path / "_pending_questions.md", [pm.id], "was applied"
    )

    return {
        "ok": True,
        "folded_sources": tombstoned_paths,
        "link_details": link_details,
        "canonical_content_hash": canonical_content_hash,
        "canonical_aliases": canonical_aliases,
        "canonical_pre_fold_undo": canonical_pre_fold_undo,
        "canonical_text_sha256": hashlib.sha256(_read_bytes(target_path)).hexdigest(),
        "coordinates_widened": coordinates_widened,
        "widen_answers": {d: qid for d, (_v, qid) in answered_dimensions.items()},
        "coordinates_kept": kept_dimensions,
        "aliases_added": aliases_added,
        "links_rewritten": links_rewritten,
    }


def _archive_stale_merge_block(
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

    Issue athenaeum#2072: used by :func:`resolve_merge`'s
    ``fold_source_already_tombstoned`` handling. That refusal is
    PERMANENT — a tombstone's ``folded_into`` is set once and never
    re-pointed at a different canonical (see
    :func:`_apply_fold_into_existing`'s step -1b) — so leaving the block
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
    archived_pm = _parse_block(block_text)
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
                for b in _split_blocks(text)
                if (pm := _parse_block(b)) is None or pm.id != archived_pm.id
            ]
        return "\n\n---\n\n".join(["# Pending Merges", *kept]) + "\n"

    _cas_rewrite(merges_path, without_archived)

    _withdraw_widen_questions_for_proposals(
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
    text, _version = _read_text_versioned(merges_path)
    if text is None:
        return []
    parsed = [(block, _parse_block(block)) for block in _split_blocks(text)]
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
        _archive_stale_merge_block(
            merges_path,
            block,
            store=store,
            location=location,
            remaining_blocks=[b for b, other in parsed if other is None or other.id != pm.id],
            reason=f"{SUPERSEDED_REASON_PREFIX}{keep_id}",
        )
        archived.append(pm.id)
    return archived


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
    holds one of the pages (athenaeum#4361).

    ``answered_at`` (issue athenaeum#1990): the decision-time metric's
    resolution timestamp, forwarded to :func:`_rewrite_block_resolved`.
    Defaults to the current instant when not supplied.

    ``rejection_cooldown_lapsed`` (issue athenaeum#2546 review finding, on a
    ``"fold-into-existing"`` approve only): forwarded to
    :func:`_apply_fold_into_existing`'s ``merge_rejected_with`` preflight —
    a plain bool, not a config knob this function resolves itself, because
    this module cannot import :mod:`athenaeum.prior_rulings` (see that
    function's docstring for the import-cycle reason). Defaults to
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
        merge_id: Id returned by :func:`list_pending_merges`.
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
            :func:`athenaeum.provenance.record_merge_provenance`) naming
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
    if not _file_present(merges_path):
        return {
            "ok": False,
            "error_code": "file_missing",
            "message": f"pending merges file not found: {merges_path}",
            "resolved_block": None,
        }
    text, merges_version = _read_text_versioned(merges_path)
    if text is None:
        return {
            "ok": False,
            "error_code": "file_missing",
            "message": f"pending merges file not found: {merges_path}",
            "resolved_block": None,
        }
    blocks = _split_blocks(text)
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
        pm = _parse_block(block_text)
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
        present = [p for p in places if _file_present(p)]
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

        if held := held_by(
            [
                *(resolve_source_path(s, store=store, location=location) for s in nameable),
                resolve_target_page(target_pm.merge_target_name, store, location=location),
            ]
        ):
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
        # :func:`classify_write_kind` uses — never by filename shape alone.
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
            # Issue athenaeum#4152: no writer's draft drops a value unasked.
            if refusal := drop_refusal(
                target_pm, str(resolved_target), _fold_sources, accept_loss=accept_loss
            ):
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
                    _read_text(target_path)
                )
            except _READ_ERRORS:
                canonical_meta = {}
            canonical_uid_for_contacts = str(
                (canonical_meta or {}).get("uid", "") or ""
            ).strip()
            with storage.undo_operation():  # one undo copy per page the fold replaces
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
                    _archive_stale_merge_block(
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
            if canonical_uid_for_contacts:
                for folded in fold_result["folded_sources"]:
                    try:
                        folded_meta, _ = parse_frontmatter(
                            _read_text(Path(folded))
                        )
                    except _READ_ERRORS:
                        continue
                    absorbed_uid = str(
                        (folded_meta or {}).get("uid", "") or ""
                    ).strip()
                    if absorbed_uid and absorbed_uid != canonical_uid_for_contacts:
                        contact_fold_pairs.append(
                            (absorbed_uid, canonical_uid_for_contacts)
                        )
                        from athenaeum.models import resolve_page_type

                        contact_fold_types[absorbed_uid] = resolve_page_type(
                            folded_meta or {}
                        )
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
            try:
                _write_text(target_path, target_pm.draft_merged_body, expect=None)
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
            s for s in target_pm.sources if _resolved(Path(s)) != _resolved(resolved_target)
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
            child_meta, _ = parse_frontmatter(_read_text(child_path))
        except (OSError, UnicodeDecodeError) as exc:
            return {
                "ok": False,
                "error_code": "attach_source_unreadable",
                "message": f"could not read source page {child_path}: {exc}",
                "resolved_block": None,
            }
        try:
            target_meta, _ = parse_frontmatter(_read_text(resolved_target))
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
            if _is_file(path):
                try:
                    text = _read_text(path)
                    meta, _ = parse_frontmatter(text)
                    if isinstance(meta, dict):
                        raw_name = meta.get("name")
                        if isinstance(raw_name, str) and raw_name.strip():
                            return raw_name.strip()
                except _READ_ERRORS:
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
        if not _is_file(src_a):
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
        if not _is_file(src_b):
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
        for fresh_block in _split_blocks(current):
            fresh_pm = _parse_block(fresh_block)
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

    _write_or_replan(merges_path, primary_body, merges_version, _replan_flush)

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
    blocks :func:`_split_blocks` still recognizes as canonical merge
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
        blocks = _split_blocks(text)
        remaining: list[str] = []
        for block_text in blocks:
            pm = _parse_block(block_text)
            if pm is None or not pm.resolved:
                remaining.append(block_text)
                continue
            archived.append(f"{block_text}\n\n**Archived**: {iso_ts}\n")
            archived_ids.append(pm.id)

        # Recompose the primary file from recognized blocks. Any leaked orphan
        # ``## From`` fragment that _split_blocks no longer treats as a block is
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

    if not _file_present(merges_path):
        return 0
    _cas_rewrite(merges_path, plan)
    if not archived:
        return 0

    _prepend_archived(archive_path, "\n\n---\n\n".join(archived))
    _withdraw_widen_questions_for_proposals(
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
    if not _is_file(path):
        return _SourceStatus(missing=True, folded=False)
    try:
        text = _read_text(path)
    except _READ_ERRORS:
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
        text = _read_text(own_target_path)
    except _READ_ERRORS:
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
    filename STEM (:func:`_apply_fold_into_existing`'s docstring) — which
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
    if not _file_present(merges_path):
        return result
    wiki_at = storage.Resolved(store, location)

    # The analysis reads the file and the pages it names; the write replaces only the
    # version that was analysed. A queue another writer changed meanwhile is analysed
    # again from its new text (bounded), never overwritten with a stale plan.
    for attempt in range(_CAS_ATTEMPTS):
        text, merges_version = _read_text_versioned(merges_path)
        if text is None:
            return result
        blocks = _split_blocks(text)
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
            pm = _parse_block(block_text)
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
            _write_text(merges_path, new_primary, expect=merges_version)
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
        _withdraw_widen_questions_for_proposals(
            merges_path.parent / "_pending_questions.md",
            [r.id for r in result.retired],
            "was retired",
        )
    if result.satisfied:
        _withdraw_widen_questions_for_proposals(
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
        text, merges_version = _read_text_versioned(merges_path)
        if text is None:
            return {"ok": False, "error_code": "id_not_found", "message": "no pending merges"}
        blocks = _split_blocks(text)
        found: tuple[int, PendingMerge] | None = None
        for i, block_text in enumerate(blocks):
            pm = _parse_block(block_text)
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
            _write_text(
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
    _withdraw_widen_questions_for_proposals(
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
    if not _file_present(merges_path):
        return result

    retired_names = {p.name for p in retired_pages}
    retired_stems = {p.stem for p in retired_pages}

    # The analysis reads the file; the write replaces only the version that was
    # analysed. A queue another writer changed meanwhile is analysed again from its
    # new text (bounded), never overwritten with a stale plan.
    for attempt in range(_CAS_ATTEMPTS):
        text, merges_version = _read_text_versioned(merges_path)
        if text is None:
            return result
        blocks = _split_blocks(text)
        result = WithdrawalResult(withdrawn=[], kept=0, applied=False)

        ts = now_iso(now)
        remaining: list[str] = []
        withdrawn_blocks: list[str] = []

        for block_text in blocks:
            pm = _parse_block(block_text)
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
            _write_text(merges_path, new_primary, expect=merges_version)
        except ConflictError:
            if attempt == _CAS_ATTEMPTS - 1:
                raise
            continue
        break

    archive_path = merges_path.parent / "_pending_merges_archive.md"
    _prepend_archived(archive_path, "\n\n---\n\n".join(withdrawn_blocks))

    _withdraw_widen_questions_for_proposals(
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
