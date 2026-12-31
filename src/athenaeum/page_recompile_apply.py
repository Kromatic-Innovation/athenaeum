# SPDX-License-Identifier: Apache-2.0
"""Page recompile: the applier for structure-only plans (issue athenaeum#2540,
slice S4 of the page-recompile design, athenaeum#2525).

:mod:`athenaeum.page_recompile` (S1, athenaeum#2534) segments a page into
addressable :class:`~athenaeum.page_recompile.Unit` objects.
:mod:`athenaeum.page_recompile_plan` (S3, athenaeum#2537) is the shadow-only
planner: it labels, groups, routes and summarises, validates every decision
in code, and appends a :class:`~athenaeum.page_recompile_plan.RecompilePlan`
to the ledger -- but writes no page. THIS module is the write side for a
``structure-only`` plan (:data:`athenaeum.page_recompile_plan.SCOPE_STRUCTURE_ONLY`):
it re-reads the live page, refuses a plan whose pinned content hash no
longer matches (AC1), re-validates every decision in code a second time
(never trusting an already-``valid`` plan blindly -- see
:func:`compute_apply` for why), computes every output page in memory
FIRST, then writes.

**Operator ruling this module exists to carry out (athenaeum#2525).** A split
page stays a REAL parent, with a summary and its identity intact, with
sub-pages beneath it linked both ways -- it must NOT degrade into an empty
link hub. The pass MAY merge near-duplicate sections, with every citation
and footnote from the merged originals surviving and the originals
reachable through the undo snapshot. This is the fix for the retired
reactive split's (``tiers._perform_oversize_page_split``, deleted by issue
athenaeum#2550) two defects named in the issue: that function replaced the
parent body with a fixed notice plus a link list, and it sliced by
heading offset so a trailing footnote block landed only on the last
child.

**Compute-first, write-last -- the same discipline the retired reactive
split followed.** Every sub-page's
full rendered text, and the parent's full new text, are built in memory by
:func:`compute_apply` before any file on disk is touched. New sub-pages are
written first (each through the storage seam, a compare-and-swap ``put``,
itself torn-write-safe); the parent is written LAST, only once every
sub-page has landed.

**Journal (AC10).** A SIGKILL between two atomic writes is not something a
``try``/``except`` in this process can ever observe -- there is no
``finally`` to run. :func:`write_apply` writes a small JSON journal
(:data:`JOURNAL_FILENAME`) to *wiki_root* BEFORE the first sub-page write,
naming every sub-page path about to be created and the parent's own
pre-image content hash (the plan's already-pinned
:attr:`~athenaeum.page_recompile_plan.RecompilePlan.content_hash`). The
journal is removed immediately after the parent write succeeds.
:func:`rollback_stale_journal` -- run at the START of every apply, per
AC10 -- reads a leftover journal and asks exactly one question: does the
parent page's CURRENT body hash still equal the journal's recorded
pre-image hash? If yes, the parent was never rewritten (the process died
before or during the sub-page writes), so every listed sub-page path is a
pure addition and is safely unlinked. If no, the parent WAS rewritten (the
process died after the parent write but before the journal was removed) --
the sub-pages it now links to must NOT be deleted; the journal is simply
cleared.

**Ledger and snapshot (AC9).** The ledger (same file
:mod:`athenaeum.page_recompile_plan` already owns,
:func:`~athenaeum.page_recompile_plan.default_page_recompile_ledger_path`)
gains one new record :data:`APPLY_KIND` per successful apply: pre/post
content hash, the git blob id of the pre-image and the id of its undo-area
entry for every touched page,
the created uids, which units landed on which destination, and -- per
merged group -- the original units' ids and hashes. :func:`write_apply`
makes exactly ONE :meth:`athenaeum.storage.filestore.FilesystemStore.snapshot` commit of
its own, after the ledger append, so a merged section's originals (no
longer live on any page) are reachable from that commit's parent.

**The pre-image is copied to the shared undo area before the page is replaced**
(athenaeum#3618). Every page this apply rewrites (the parent, each move target, each
page an attach rewrites) is first copied with :func:`athenaeum.storage.put_undo_for_path`,
the same on a git store, a synced folder and a plain directory, and the ledger row of
that page carries the entry's id as ``undo_id``. A copy that cannot be written refuses
the apply before anything is written (an attach whose pair cannot be copied is reported
as a refused attach). ``athenaeum recompile undo`` restores from that entry while it is
inside the undo window (``librarian.undo_window_days``); the apply's snapshot commit, and
the blob id below, are the git store's own history and the fallback after the window.

**The pre-image blob id names the page's RAW on-disk bytes** (issue
athenaeum#2541), not a re-render of its parsed frontmatter -- see
:attr:`ComputedApply.parent_pre_text` for what went wrong when it did.
One residual limit remains and is deliberate: a blob id only RESOLVES if
those bytes were ever committed, and this function snapshots AFTER its
write, so a page that no earlier snapshot ever captured has its pre-image
in no git object at all (the undo-area copy above is what covers it within the
window). :mod:`athenaeum.page_recompile_undo` treats a pre-image that neither
source can supply exactly like a page edited since the apply -- it writes nothing
and queues a decision item -- which is correct conservative behaviour, not a gap
to code around here.

**Cross-page actions, added by issue athenaeum#2548 (slice S7).** This
module was structure-only: it refused any plan whose
:attr:`~athenaeum.page_recompile_plan.RecompilePlan.scope` was not
:data:`~athenaeum.page_recompile_plan.SCOPE_STRUCTURE_ONLY`. It now also
carries out the four cross-page actions and an alias move, under one extra
condition the structure-only path does not have: an **approved
``page-recompile`` decision item**. :func:`_cross_page_approval_refusal` is
that gate, and it consults no mode -- AC8 requires the refusal to hold in
every mode, ``auto`` included.

The four, and the one AC that shapes each:

* ``move:<uid>`` -- the units are inserted VERBATIM on the target before
  its footnote block, under their own headings, with no wrapper heading and
  no edit to anything already there; their footnote definitions travel with
  them, renumbered on collision (AC1, :func:`_build_relocated_body` /
  :func:`_insert_relocated`). The move is REFUSED when the target's read
  scope is wider than the source's (AC2, :func:`access_widening_reason`),
  and is never refused for SIZE -- a target that ends up over the threshold
  is flagged ``needs_split`` and becomes a candidate instead (AC4).
* ``standalone:<group>`` -- a new page with a new uid and a name and type
  validated against the deployment schema, with NO relation to the source
  page (AC5). A proposed name that already resolves is converted to a
  ``move`` by the planner
  (:func:`athenaeum.page_recompile_plan.resolve_standalone_groups`) and
  refused here, never converted a second time.
* ``attach:<uid>`` / ``attach-self-under:<uid>`` -- the relation is set
  through :func:`athenaeum.page_relations.set_relation` with
  ``via="attach"``, which changes no body text beyond the breadcrumb and
  the Sub-pages rendering, and never renames the attached page (AC6).
* ``move-alias:<uid>:<alias>`` -- an alias leaves the parent ONLY when the
  plan lists it (AC12).

A unit that carries no citation and lands on another page gets one added
relocation footnote naming the page it came from and the plan id (AC3,
:func:`relocation_note`); a unit that already cites something gets nothing
added.

**Out of scope (per both issues).** Undo (:mod:`athenaeum.page_recompile_undo`),
the nightly phase, auto-apply, renaming an attached page, and rewriting a
target page's existing content.

**One residual limit, deliberately not closed here.** The AC10 journal
covers CREATED pages: a process killed between two writes has its new
pages unlinked by :func:`rollback_stale_journal`. An existing move target
is not a pure addition, so the journal cannot reverse it the same way --
within the process :func:`write_apply` restores every already-written
target from :attr:`TargetPageEdit.pre_text` if a later write raises, but a
SIGKILL has no such moment. The visible consequence is the conservative
one: the target keeps its moved units while the parent still has them too,
which the next scan sees as duplication and the apply's own snapshot
commit can revert wholesale. Recording pre-image TEXT in the journal would
close it and is a bigger question than this slice should settle (it would
put page bodies in a sidecar file).

Layering: L4 domain/pipeline, the same layer as its siblings
:mod:`athenaeum.page_recompile` and :mod:`athenaeum.page_recompile_plan`
(same-layer imports are permitted by ``tests/test_layer_boundary.py``).
Imports :mod:`athenaeum.page_relations` (L3) for the relation primitives
this module reuses rather than duplicates, :mod:`athenaeum.page_settings` (L2),
:mod:`athenaeum.storage.filestore`, :mod:`athenaeum.footnote_markers` and
:mod:`athenaeum.models` (all L1/L0), and :mod:`athenaeum.storage.filestore` (L0/L1) for
:class:`~athenaeum.storage.filestore.FilesystemStore`. Issue athenaeum#2550 AC6 added a
function-local import of :mod:`athenaeum.answers` and :mod:`athenaeum.tiers`
(both L4, same-layer) inside :func:`_archive_oversize_notices_for_applied_plan`
-- the oversize-family notice archived there is matched/removed with the
same primitives :func:`~athenaeum.tiers.tier4_escalate`'s own dedup and
:func:`~athenaeum.tiers.close_moot_notices` already use, rather than a
third parallel implementation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from dataclasses import replace as dataclasses_replace
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.clock import now_iso
from athenaeum.declared_relationships import (
    DECLARED_MERGE_REJECTION,
    DeclaredRelationshipFacts,
    declared_relationship,
)
from athenaeum.footnote_markers import FOOTNOTE_DEF_RE, INLINE_MARKER_RE, parse_footnote_definitions
from athenaeum.intake_destination import (
    destination_for_new_entity,
    vault_page_exists,
)
from athenaeum.merge_resolution import add_merge_rejected_with_to_frontmatter
from athenaeum.models import (
    EntityIndex,
    TokenUsage,
    WikiEntity,
    effective_audience,
    generate_uid,
    parse_frontmatter,
    render_frontmatter,
)
from athenaeum.page_labels import Labels, labels_of, may_join
from athenaeum.page_names import public_name
from athenaeum.page_recompile import (
    PRIVATE_PLACE_HINT,
    PRIVATE_PLACE_REASON,
    SegmentResult,
    belongs_in_a_private_place,
    check_conservation,
    check_marker_resolution,
    decode_page_text,
    segment_page,
)
from athenaeum.page_recompile_plan import (
    ALIAS_MOVE_VERB,
    PAGE_ACTIONS,
    PAGE_RECOMPILE_LEDGER_VERSION,
    SCOPE_STRUCTURE_ONLY,
    SHARED_VERB,
    MergedSection,
    PlanGroup,
    PlanIssue,
    RecompilePlan,
    _append_record,
    default_page_recompile_ledger_path,
    find_plan_record,
    normalise_unit_text,
    page_content_hash,
    parse_alias_move,
    parse_shared_subject,
    plan_from_record,
    read_page_recompile_ledger,
    split_disposition,
    split_summary_sentences,
    verify_summary,
)
from athenaeum.page_recompile_queue import (
    QUEUE_KIND,
    VERDICT_APPROVE,
    VERDICT_APPROVE_STRUCTURE_ONLY,
)
from athenaeum.page_relations import (
    ROLE_CHILD,
    ChildRef,
    RelationError,
    _ancestor_uids,
    _children_display_rows,
    _index_pages_by_uid,
    _is_child_relation_row,
    _read_meta,
    _related_rows,
    apply_breadcrumb,
    apply_sub_pages_section,
    is_inactive_relation_target,
    read_relations,
    resolve_page_meta_by_uid,
    set_relation,
)
from athenaeum.page_settings import (
    resolve_page_recompile_min_parent_chars,
    resolve_page_size_threshold_chars,
    resolve_shared_content_page_type,
)
from athenaeum.privacy_decide import UndecidedText
from athenaeum.screening import more_restrictive
from athenaeum.storage import (
    AccessDenied,
    ConflictError,
    HeldPublicWrite,
    ReadOnlySurfaceError,
    SurfaceNotIndexedError,
    carry_clears,
    carry_put_back,
    clear_page_ref,
    content_reader_for,
    dir_view,
    in_the_pages_that_are_read,
    load_entity_index,
    note_vault_page,
    open_history_store,
    put_undo_for_path,
    read_file,
    refuse_read_only_write,
    remove_file,
    resolve_locator_surfaces,
    store_config,
    undo_operation,
    vault_for_path,
    write_file,
)
from athenaeum.store_links import admit_page_write
from athenaeum.stricter_note import keep_pointers

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# The ledger (AC9): one new record kind in the SAME file page_recompile_plan
# already owns.
# ---------------------------------------------------------------------------

#: Record kind for a successfully-applied plan (AC9), a sibling of
#: :data:`athenaeum.page_recompile_plan.LABEL_KIND` /
#: :data:`athenaeum.page_recompile_plan.PLAN_KIND` in the same append-only file.
APPLY_KIND = "apply"

#: Sidecar journal filename under ``wiki_root`` (AC10). Distinct from the
#: ledger (``_page_recompiles.jsonl``): the journal is a transient,
#: removed-on-success marker, never an audit record.
JOURNAL_FILENAME = "_page_recompile_apply.journal.json"


#: How many times :func:`write_apply` re-reads, re-validates and re-computes a plan after a
#: page it was about to write changed underneath it (a ``ConflictError`` from a
#: compare-and-swap ``put``), before it gives up with ``reason`` ``conflict``.
_MAX_APPLY_ATTEMPTS = 5

#: ``ApplyOutcome.reason`` prefix when the page set kept changing for every attempt.
REASON_CONFLICT = "conflict"


def _read_page_versioned(path: Path) -> tuple[str, str]:
    """``(text, version)`` of the page at *path*; the version is read BEFORE the bytes.

    A write that is later made with ``expect=version`` is refused when anything replaced
    the page after this call, whichever side of the content read the change landed on.
    Raises :class:`FileNotFoundError` when there is no such file and
    :class:`UnicodeDecodeError` when it is not UTF-8; a storage refusal propagates.
    """
    files = dir_view(path.parent).files
    meta = files.meta(path.name)
    raw = files.read(path.name)
    if meta is None or raw is None:
        raise FileNotFoundError(str(path))
    return decode_page_text(raw), meta.version


def _reread_page(path: Path) -> str:
    """The page's text as it is on disk now (the post-write byte checks)."""
    raw = read_file(path)
    if raw is None:
        raise FileNotFoundError(str(path))
    return decode_page_text(raw)


def _undo_copy(
    store: StorageFacade,
    path: Path,
    cache_dir: Path | str | None = None,
) -> str:
    """Copy the page at *path* into the shared undo area; the entry id (athenaeum#3618).

    The same on every storage medium. Raises when the copy cannot be written, and the
    caller then replaces nothing.

    The copy is filed through *store*, the store the page is read and written through,
    not through a facade built from the ``config`` :func:`write_apply` received. The
    two pick the same undo area unless a caller passes an in-memory storage config that
    disagrees with the store's own. The undo reads the entry back by its id
    (``read_undo``), so the read side does not depend on which of the two filed it.
    """
    return put_undo_for_path(store, str(path), cache_dir=cache_dir)


def _put_page(path: Path, text: str, *, expect: str | None) -> str:
    """Write one page and return its new version. ``expect=None`` creates and refuses an
    existing file; a version replaces only that version (``ConflictError`` otherwise).

    The one place :func:`write_apply` writes a page, so a test can inject a failure here.
    """
    return write_file(path, text.encode("utf-8"), expect=expect)


def _delete_page(path: Path, *, expect: str) -> bool:
    """Remove a page this apply created, only while it is still the version it wrote."""
    return dir_view(path.parent).files.delete(path.name, expect=expect)


def _rollback_apply(
    written: Sequence[tuple[Path, str]], restored: Sequence[tuple["TargetPageEdit", str]]
) -> None:
    """Undo the writes of one failed attempt, newest first.

    A page is put back (or removed) only while it is still the version this apply wrote
    there: one that changed since belongs to whoever changed it and is left alone. A
    storage refusal is raised once the rest of the rollback has run.

    A page whose old text is held (athenaeum#4002) keeps the new text, and the pages this
    apply made then stay too: they may have the only copy of what moved. The old text is
    in the undo area.
    """
    refusal: AccessDenied | None = None
    held = False
    for target, version in reversed(restored):
        try:
            _put_page(target.path, target.pre_text, expect=version)
        except ConflictError:
            log.warning("page-recompile rollback: %s changed since it was written", target.path)
        except AccessDenied as exc:
            refusal = refusal or exc
        except HeldPublicWrite:
            held = True
        except OSError:  # pragma: no cover - defensive
            pass
    if held:
        log.error("page-recompile rollback: not complete, because an old page text is held")
        written = ()
    removed: list[Path] = []
    for path, version in reversed(written):
        try:
            _delete_page(path, expect=version)
            removed.append(path)
        except ConflictError:
            log.warning("page-recompile rollback: %s changed since it was written", path)
        except AccessDenied as exc:
            refusal = refusal or exc
        except OSError:
            pass
    _prune_removed(removed)
    if refusal is not None:
        raise refusal


def _prune_removed(paths: list[Path]) -> None:
    """Pages this pass removed leave the body-address index (athenaeum#4241)."""
    from athenaeum.registry import prune_body_email_index

    for wiki in {path.parent for path in paths}:
        prune_body_email_index(wiki, [p.name for p in paths if p.parent == wiki])


def _git_blob_id(content: bytes) -> str:
    """The git blob sha a ``git add`` of *content* would produce (AC9).

    Computed directly from the standard git object-hashing algorithm
    (``sha1("blob {len}\\0" + content)``) rather than shelling out to
    ``git hash-object`` -- deterministic, works even when *wiki_root* is not
    (or is not yet) a git repository, and needs no subprocess for a value
    this module only ever reads back out of its own ledger record.
    """
    header = f"blob {len(content)}\0".encode("ascii")
    return hashlib.sha1(header + content).hexdigest()


def _write_journal(
    store: StorageFacade,
    *,
    plan_id: str,
    uid: str,
    parent_path: Path,
    pre_content_hash: str,
    new_paths: Sequence[Path],
    location: str | None = None,
) -> None:
    wiki_path = store.directory("wiki", location=location)
    payload = {
        "plan_id": plan_id,
        "uid": uid,
        "parent_path": str(parent_path),
        "pre_content_hash": pre_content_hash,
        "new_paths": [str(p) for p in new_paths],
    }
    dir_view(wiki_path).files.put(
        JOURNAL_FILENAME, (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    )


def _remove_journal(store: StorageFacade, *, location: str | None = None) -> None:
    wiki_path = store.directory("wiki", location=location)
    try:
        dir_view(wiki_path).files.delete(JOURNAL_FILENAME)
    except AccessDenied:
        raise
    except OSError:
        pass


def rollback_stale_journal(
    store: StorageFacade, *, location: str | None = None
) -> dict[str, Any] | None:
    """Roll back a journal left behind by a killed process (AC10).

    Run at the start of every apply (and safe to run at the start of any
    other recompile entry point too -- it is a no-op when no journal
    exists). See the module docstring for the "did the parent actually get
    rewritten" question this answers before deciding whether the listed
    sub-page paths are safe to delete.

    Returns the journal's parsed payload (for logging), or ``None`` when
    there was no journal, or it could not be read as JSON (in which case it
    is still removed -- a journal this module cannot interpret must not
    block every future apply forever).
    """
    wiki_path = store.directory("wiki", location=location)
    journal = dir_view(wiki_path).files
    journal_bytes = journal.read(JOURNAL_FILENAME)
    if journal_bytes is None:
        return None
    try:
        raw = json.loads(decode_page_text(journal_bytes))
    except json.JSONDecodeError:
        raw = None
    data = raw if isinstance(raw, dict) else None

    parent_rewritten = False
    if data is not None:
        parent_path_str = data.get("parent_path")
        pre_hash = data.get("pre_content_hash")
        if isinstance(parent_path_str, str) and isinstance(pre_hash, str):
            try:
                parent_bytes = read_file(Path(parent_path_str))
            except AccessDenied:
                raise
            except OSError:
                parent_bytes = None
            text = None if parent_bytes is None else decode_page_text(parent_bytes)
            if text is not None:
                _, body = parse_frontmatter(text)
                if page_content_hash(body) != pre_hash:
                    parent_rewritten = True

    if data is not None and not parent_rewritten:
        for raw_path in data.get("new_paths", []):
            if not isinstance(raw_path, str):
                continue
            # A journal records no versions (the process that wrote it is gone), so a
            # created page is removed unconditionally, as it always was.
            try:
                remove_file(Path(raw_path))
            except AccessDenied:
                raise
            except OSError:
                pass

    _remove_journal(store, location=location)
    return data


# ---------------------------------------------------------------------------
# Pure text helpers: joining relocated units, heading renormalisation
# (AC5's one permitted content edit besides footnote renumbering).
# ---------------------------------------------------------------------------


def _join_units(texts: Iterable[str]) -> str:
    """Concatenate *texts* with at least one blank line between pieces.

    Never alters a piece's own bytes (AC5: "byte-for-byte copies") -- it only
    INSERTS a separator between pieces that do not already end in a blank
    line, which relocated content needs regardless of whether its original
    neighbour is still adjacent on the new page.
    """
    out: list[str] = []
    for text in texts:
        if not text:
            continue
        out.append(text)
        if not text.endswith("\n\n"):
            out.append("\n" if text.endswith("\n") else "\n\n")
    return "".join(out)


#: A top-level ATX heading line, anchored like
#: ``athenaeum.tiers._SECTION_HEADING_RE`` (the same shape the segmenter's
#: own heading grouping already keys on).
_LEADING_HEADING_RE = re.compile(r"^(#{1,6})([ \t])")


def renormalise_heading(text: str, *, target_level: int = 2) -> str:
    """Re-level every heading line in *text* so its FIRST heading becomes
    ``target_level`` (AC5's one permitted structural edit besides footnote
    renumbering), shifting any deeper heading in the same unit by the same
    delta. A no-op when *text* carries no leading heading, or its leading
    heading is already at *target_level*.
    """
    match = _LEADING_HEADING_RE.match(text)
    if match is None:
        return text
    current = len(match.group(1))
    if current == target_level:
        return text
    delta = target_level - current

    def _shift(line_match: "re.Match[str]") -> str:
        depth = len(line_match.group(1))
        new_depth = max(1, min(6, depth + delta))
        return "#" * new_depth + line_match.group(2)

    return re.sub(r"^(#{1,6})([ \t])", _shift, text, flags=re.MULTILINE)


def _render_footnote_block(labels: Iterable[str], definitions: Mapping[str, str]) -> str:
    """``[^label]: text`` lines for *labels* found in *definitions*, sorted.

    AC6: every definition's TEXT is copied unchanged from the original --
    this never synthesises or edits a definition, only selects which already
    -verbatim definitions land on one destination page.
    """
    ordered = sorted(label for label in set(labels) if label in definitions)
    if not ordered:
        return ""
    return "\n".join(f"[^{label}]: {definitions[label]}" for label in ordered) + "\n"


def _first_colliding_label(pairs: Iterable[tuple[str, str]]) -> str | None:
    """The first label in *pairs* whose text disagrees with an earlier
    occurrence of the SAME label, or ``None`` (AC5's footnote-label
    renumbering-on-collision clause).

    **Why renumbering itself is not implemented, and why this check still
    is (athenaeum#2540).** A structure-only plan draws every unit -- and
    therefore every footnote definition -- from exactly ONE source page,
    whose label namespace :func:`athenaeum.footnote_markers.parse_footnote_definitions`
    has ALREADY deduped to unique ("a repeated label keeps the FIRST
    definition", that function's own docstring). Two pieces landing on one
    destination can therefore never legitimately disagree about what a
    shared label means -- renumbering code written today would be dead
    code, never exercised by any input this applier can receive. AC5
    *permits* renumbering as an allowed edit; it does not mandate writing
    it, and cross-page moves (where a SECOND source page's own label
    namespace could genuinely collide with this one) are explicitly out of
    scope for this issue.

    What this function converts is "reasoned unreachable" into "enforced
    unreachable": it is wired into every destination's footnote assembly
    (:func:`compute_apply`) and ACTUALLY RUNS on every apply, so if a
    future slice adds cross-page moves without first implementing
    renumbering, this starts firing immediately -- loudly refusing the
    plan with no write -- instead of the destination silently keeping
    whichever lookup happened to run last and shipping two different
    claims under one label. A slice that adds cross-page moves must
    implement real renumbering (:func:`athenaeum.page_decompose._renumber`
    is the model -- rewrite every colliding label to a free one on that
    destination) rather than relying on this assertion to keep passing.
    """
    seen: dict[str, str] = {}
    for label, text in pairs:
        if label in seen:
            if seen[label] != text:
                return label
            continue
        seen[label] = text
    return None


# ---------------------------------------------------------------------------
# Cross-page text and access primitives (issue athenaeum#2548, slice S7).
# ---------------------------------------------------------------------------


def _label_namespace(body: str) -> set[str]:
    """Every footnote label *body* already occupies -- definitions AND bare
    inline refs alike.

    Same rule :func:`athenaeum.page_decompose._next_numeric_label` applies
    for the same reason: a dangling ref with no definition still owns its
    label, and handing it to an incoming unit would silently re-point an
    existing marker at relocated content.
    """
    used = set(parse_footnote_definitions(body))
    used |= {match.group(1) for match in INLINE_MARKER_RE.finditer(body)}
    return used


def _free_label(used: "set[str]", preferred: str) -> str:
    """*preferred* if it is free on a destination, else ``<preferred>-2``,
    ``-3``, ... (AC1's "renumbered on collision").

    Suffixing rather than renumbering to the next free INTEGER (which is
    what :func:`athenaeum.page_decompose._next_numeric_label` does for a
    single bullet) keeps the relocated marker legible against its source:
    ``src-2`` arriving on a page that already has its own ``src-2`` becomes
    ``src-2-2``, so a reader of the destination can still see which label
    the definition travelled under.
    """
    if preferred not in used:
        return preferred
    suffix = 2
    while f"{preferred}-{suffix}" in used:
        suffix += 1
    return f"{preferred}-{suffix}"


def _renumber_markers(text: str, mapping: "Mapping[str, str]") -> str:
    """Rewrite every inline ``[^old]`` in *text* whose label *mapping*
    renames (AC1). A label absent from *mapping* is left exactly as it is,
    so a unit whose labels did not collide is byte-identical.

    :func:`athenaeum.page_decompose._renumber` is the model named by
    :func:`_first_colliding_label`'s own docstring; it rewrites EVERY marker
    on a bullet to one label because a bullet carries exactly one fact. A
    unit can cite several, so this is the per-label form of the same edit.
    """
    if not mapping:
        return text

    def _replace(match: "re.Match[str]") -> str:
        label = match.group(1)
        return f"[^{mapping.get(label, label)}]"

    return INLINE_MARKER_RE.sub(_replace, text)


def _append_marker(text: str, label: str) -> str:
    """Append one ``[^label]`` marker to *text*'s last non-blank character,
    preserving its trailing whitespace exactly (AC3).

    Appending INSIDE the trailing newlines rather than after them keeps the
    marker attached to the prose it annotates: a marker on its own line
    after a blank line would render as a new paragraph.
    """
    stripped = text.rstrip()
    return f"{stripped}[^{label}]{text[len(stripped) :]}"


def relocation_note(source_name: str, source_uid: str, plan_id: str) -> str:
    """The AC3 relocation footnote's definition text: the page the unit came
    from and the plan that moved it.

    Public because it is the one place the wording lives -- a test asserting
    AC3 reads it from here rather than restating a sentence that would then
    be free to drift.
    """
    return (
        f"**Relocated from:** [[{source_uid}|{source_name}]] "
        f"by page-recompile plan {plan_id or '(unrecorded)'}"
    )


def _insert_relocated(target_body: str, section: str, definition_lines: "Sequence[str]") -> str:
    """Place *section* and *definition_lines* into *target_body* (AC1).

    The same placement rule as :func:`athenaeum.page_decompose._insert_fact`,
    which the issue's Plan names: the incoming content goes immediately
    BEFORE the first footnote-definition line (so it reads as the last of
    the page's prose, never as part of the bibliography) and the incoming
    definitions go immediately after the LAST one (so the bibliography stays
    one contiguous block). A target with no footnote definitions at all gets
    both appended.

    *section* is inserted VERBATIM, under its own headings, with no wrapper
    heading added -- AC1's own words. Nothing already on *target_body* is
    rewritten.
    """
    lines = target_body.split("\n")
    block = section.rstrip("\n").split("\n") if section.strip() else []
    definitions = [line for line in definition_lines if line.strip()]
    if not block and not definitions:
        return target_body

    def_indices = [index for index, line in enumerate(lines) if FOOTNOTE_DEF_RE.match(line)]
    if not def_indices:
        while lines and not lines[-1].strip():
            lines.pop()
        if block:
            lines.extend([""] + block)
        if definitions:
            lines.extend([""] + definitions)
        lines.append("")
        return "\n".join(lines)

    first, last = def_indices[0], def_indices[-1]
    shift = 0
    if block:
        lines[first:first] = block + [""]
        shift = len(block) + 1
    if definitions:
        insert_at = last + shift + 1
        lines[insert_at:insert_at] = definitions
    return "\n".join(lines)


def access_widening_reason(
    source_meta: "Mapping[str, Any]",
    target_meta: "Mapping[str, Any]",
    labels: Labels | None = None,
) -> str:
    """Why *target_meta*'s read scope is WIDER than *source_meta*'s, or ``""``
    (AC2 -- a hard refusal, never a warning).

    Three independent ways a destination can be wider, checked in order of
    how much they widen:

    1. the target is world-readable (``access: open``) and the source is
       not;
    2. the target grants an ``audience:`` role the source does not -- the
       fine-grained half of the athenaeum#312 read-scoping control, which a
       coarse ``access:`` comparison alone would miss entirely;
    3. the target's coarse ``access:`` level is less restrictive than the
       source's, per :func:`athenaeum.screening.more_restrictive` (the
       repo's one ordering of ``open`` < ``internal`` < ``confidential`` <
       ``personal``, reused rather than re-ranked here).

    **An absent or malformed ``access:`` on the target reads as WIDEST**,
    because ``more_restrictive`` ranks an unknown level below ``open``. That
    is the fail-closed direction for this check: a move onto a page whose
    access cannot be established is refused rather than assumed safe.
    """
    if labels is not None and not may_join(
        labels.of(render_frontmatter(dict(source_meta))),
        labels.of(render_frontmatter(dict(target_meta))),
        labels.order,
    ):
        return "the target's label does not take the source's text (privacy.labels)"
    source_access = str(source_meta.get("access") or "")
    target_access = str(target_meta.get("access") or "")
    source_roles, source_public = effective_audience(dict(source_meta))
    target_roles, target_public = effective_audience(dict(target_meta))
    if target_public and not source_public:
        return (
            f"the target is world-readable (access: {target_access or '(none)'}) "
            f"and the source is not (access: {source_access or '(none)'})"
        )
    extra_roles = sorted(target_roles - source_roles)
    if extra_roles:
        return "the target grants audience role(s) the source does not: " + ", ".join(extra_roles)
    if source_access.strip().lower() != target_access.strip().lower() and (
        more_restrictive(target_access, source_access) == source_access
    ):
        return (
            f"the target's access ({target_access or '(none)'}) is wider than "
            f"the source's ({source_access or '(none)'})"
        )
    return ""


def _derive_description(summary: str) -> str:
    """A one-line ``description:`` for the recompiled parent (AC2).

    The summary's first sentence, citation markers stripped (a frontmatter
    scalar is not the place for a ``[^label]`` marker), truncated to a safe
    length. Falls back to the whole (stripped) summary when it has no
    sentence-ending punctuation at all.
    """
    sentences = split_summary_sentences(summary)
    text = sentences[0] if sentences else summary.strip()
    text = INLINE_MARKER_RE.sub("", text).strip()
    return text[:300]


def _str_field(meta: Mapping[str, Any], key: str) -> str | None:
    """*meta*'s *key* value when it is a non-empty string, else ``None``.

    Used to inherit a parent's dimension-registry "coordinate" fields onto
    a new sub-page (AC4) without passing a non-string frontmatter value
    (e.g. a stray list) straight into a :class:`WikiEntity` field typed
    ``str | None``.
    """
    value = meta.get(key)
    return value if isinstance(value, str) and value else None


def _declared_types(store: StorageFacade, *, location: str | None = None) -> frozenset[str]:
    """Every type name this DEPLOYMENT accepts (issue athenaeum#2548 AC5):
    the operator-editable ``wiki/_schema/types.md`` registry union the
    package's own :data:`athenaeum.schemas.KNOWN_TYPES`.

    Both halves, because the two legitimately drift in either direction --
    :func:`athenaeum.entity_schema.declared_entity_classes`'s own docstring
    records a real corpus where a live class was absent from ``types.md``.
    A standalone page is refused only when its type is in NEITHER, which is
    the same union :func:`athenaeum.schemas.validate_wiki_meta` warns
    against.
    """
    from athenaeum.entity_schema import declared_entity_classes
    from athenaeum.schemas import KNOWN_TYPES

    return frozenset(KNOWN_TYPES) | declared_entity_classes(store, location=location)


def _schema_validation_issue(
    rendered: str, declared_types: "frozenset[str]", name: str
) -> PlanIssue | None:
    """A :class:`PlanIssue` when *rendered*'s frontmatter does not validate
    against the deployment schema (issue athenaeum#2548 AC5), else ``None``.

    Runs the SAME gate :mod:`athenaeum.page_decompose` and
    :mod:`athenaeum.intake` run on a page they create
    (:func:`athenaeum.schemas.validate_wiki_meta`), with this deployment's
    declared types passed in so a legitimately-declared type does not warn.
    Only the error SHAPE is carried into the issue detail -- never
    ``str(exc)``, which embeds the offending value and would put corpus
    content into a CLI error (the rule
    :func:`athenaeum.page_decompose._validation_error_shape` exists for).
    """
    from pydantic import ValidationError

    from athenaeum.page_decompose import _validation_error_shape
    from athenaeum.schemas import validate_wiki_meta

    meta, _body = parse_frontmatter(rendered)
    if not isinstance(meta, dict):
        return PlanIssue("standalone-frontmatter-not-a-mapping", name)
    try:
        validate_wiki_meta(dict(meta), declared_types=sorted(declared_types))
    except ValidationError as exc:
        return PlanIssue("standalone-schema-invalid", f"{name}: {_validation_error_shape(exc)}")
    return None


@dataclass(frozen=True)
class _RelocatedBody:
    """The text one destination receives from a set of relocated units."""

    section: str
    definitions: tuple[str, ...]
    inserted_texts: tuple[str, ...]


def _build_relocated_body(
    *,
    unit_ids: "Sequence[str]",
    units_by_id: "Mapping[str, Any]",
    source_definitions: "Mapping[str, str]",
    destination_body: str,
    source_name: str,
    source_uid: str,
    plan_id: str,
) -> _RelocatedBody:
    """The section and footnote definitions *unit_ids* contribute to one
    destination (issue athenaeum#2548 AC1/AC3).

    Three rules, all of them AC text:

    * every unit's text is copied VERBATIM, under its own headings, with no
      wrapper heading added -- the ONLY edits are footnote renumbering and
      the AC3 relocation marker, each of which an AC explicitly permits;
    * a definition whose label is already taken on *destination_body* with
      DIFFERENT text is renumbered (:func:`_free_label`) and every marker
      citing it in the moved text is rewritten (:func:`_renumber_markers`);
      a label free on the destination, or already there with the identical
      definition, travels unchanged and is not duplicated;
    * a unit that carries NO citation gets exactly one added relocation
      footnote naming the page it came from and the plan id
      (:func:`relocation_note`). A unit that already carries one gets
      nothing added. All the uncited units landing on one destination share
      ONE definition -- the fact being recorded is identical for each of
      them -- so each unit still carries exactly one added marker.
    """
    used = _label_namespace(destination_body)
    destination_definitions = parse_footnote_definitions(destination_body)
    mapping: dict[str, str] = {}
    definitions: list[str] = []

    for unit_id in unit_ids:
        for label in units_by_id[unit_id].footnote_labels:
            if label in mapping:
                continue
            text = source_definitions.get(label, "")
            if label in used and destination_definitions.get(label) != text:
                mapping[label] = _free_label(used, label)
            else:
                mapping[label] = label
            used.add(mapping[label])
            if destination_definitions.get(mapping[label]) != text:
                definitions.append(f"[^{mapping[label]}]: {text}")

    relocation_label = ""
    inserted: list[str] = []
    for unit_id in unit_ids:
        unit = units_by_id[unit_id]
        if unit.footnote_labels:
            inserted.append(_renumber_markers(unit.text, mapping))
            continue
        if not relocation_label:
            relocation_label = _free_label(used, f"reloc-{plan_id}" if plan_id else "reloc")
            used.add(relocation_label)
            definitions.append(
                f"[^{relocation_label}]: {relocation_note(source_name, source_uid, plan_id)}"
            )
        inserted.append(_append_marker(unit.text, relocation_label))

    return _RelocatedBody(
        section=_join_units(inserted),
        definitions=tuple(definitions),
        inserted_texts=tuple(inserted),
    )


def _attachment_issues(
    index_map: "Mapping[str, Path]",
    *,
    child_uid: str,
    parent_uid: str,
    prospective_children: "Mapping[str, Sequence[str]]",
) -> list[PlanIssue]:
    """Every reason :func:`athenaeum.page_relations.set_relation` would
    refuse this attach, checked BEFORE any page is written (issue
    athenaeum#2548 AC6).

    ``set_relation`` is the one writer and it is the one that enforces
    these invariants -- but it raises at WRITE time, and this module's whole
    discipline is that every refusal is known before the first byte lands.
    So the same five conditions are re-asked here from the same primitives
    (:func:`athenaeum.page_relations.read_relations`,
    :func:`~athenaeum.page_relations._ancestor_uids`,
    :func:`~athenaeum.page_relations.is_inactive_relation_target`), never
    from a second copy of the rules. ``set_relation`` is still the one that
    writes, and :func:`write_apply` still reports a refusal from it, so
    this is a pre-check, not a replacement.

    *prospective_children* lets the caller declare children a page is about
    to GAIN in this same apply (the recompiled parent's new sub-pages),
    which disk cannot yet show: without it an ``attach-self-under`` on a
    page that is simultaneously being split would pass here and then be
    refused by ``set_relation`` after the parent had already been written.
    """
    child_path = index_map.get(child_uid)
    if child_path is None:
        return [PlanIssue("attach-unknown-page", child_uid)]
    parent_path = index_map.get(parent_uid)
    if parent_path is None:
        return [PlanIssue("attach-unknown-page", parent_uid)]

    parent_meta = _read_meta(parent_path)
    if child_uid == parent_uid or child_uid in _ancestor_uids(index_map, parent_meta):
        return [PlanIssue("attach-would-form-a-cycle", f"{child_uid} under {parent_uid}")]
    if is_inactive_relation_target(parent_meta):
        return [PlanIssue("attach-parent-inactive", parent_uid)]

    child_relations = read_relations(_read_meta(child_path))
    if child_relations.parent is not None and child_relations.parent.uid != parent_uid:
        return [PlanIssue("attach-child-already-has-a-parent", child_uid)]
    if read_relations(parent_meta).parent is not None:
        return [PlanIssue("attach-would-nest-three-levels", parent_uid)]
    child_children = list(prospective_children.get(child_uid, [])) or [
        c.uid for c in child_relations.children
    ]
    if child_children:
        return [PlanIssue("attach-would-nest-three-levels", child_uid)]
    return []


def _declared_facts(meta: Mapping[str, Any]) -> DeclaredRelationshipFacts:
    def _strs(key: str) -> list[str]:
        raw = meta.get(key)
        return [str(r) for r in raw if isinstance(r, str)] if isinstance(raw, list) else []

    name = meta.get("name")
    return DeclaredRelationshipFacts(
        name=name if isinstance(name, str) else "",
        merge_rejected_with=_strs("merge_rejected_with"),
        aliases=_strs("aliases"),
    )


def find_never_merge_rulings(
    plan: Any,
    store: StorageFacade,
    source_meta: Mapping[str, Any],
    *,
    location: str | None = None,
) -> list[dict[str, Any]]:
    """Cross-page targets of *plan* the source page is ruled never-merge with
    (issue athenaeum#2651).

    One row per distinct target uid named by a ``move:<uid>`` disposition or an
    ``attach`` / ``attach-self-under`` / ``move-alias`` page action whose page
    is linked to the source by ``merge_rejected_with`` (either direction,
    alias-aware, via :func:`declared_relationship`). The result is a FLAG for
    the ``page-recompile`` decision item -- it never blocks the plan. A target
    that does not resolve on disk contributes nothing.
    """
    source_facts = _declared_facts(source_meta)
    hits: dict[str, dict[str, Any]] = {}

    def _note(uid: str, via: str, units: int) -> None:
        if not uid:
            return
        row = hits.get(uid)
        if row is None:
            target_meta = resolve_page_meta_by_uid(store, uid, location=location)
            if target_meta is None:
                hits[uid] = {}
                return
            if (
                declared_relationship(source_facts, _declared_facts(target_meta))
                != DECLARED_MERGE_REJECTION
            ):
                hits[uid] = {}
                return
            row = {
                "target_uid": uid,
                "target_name": str(target_meta.get("name") or uid),
                "via": [],
                "units": 0,
            }
            hits[uid] = row
        if row:
            if via not in row["via"]:
                row["via"].append(via)
            row["units"] += units

    for _unit_id, disposition in plan.dispositions:
        verb, argument = split_disposition(disposition)
        if verb == "move":
            _note(argument, "move", 1)
    for action in plan.page_actions:
        verb, argument = split_disposition(action)
        if verb == ALIAS_MOVE_VERB:
            parsed = parse_alias_move(action)
            if parsed is not None:
                _note(parsed[0], verb, 0)
        elif verb in PAGE_ACTIONS:
            _note(argument, verb, 0)
    return [row for row in hits.values() if row]


# ---------------------------------------------------------------------------
# The compute step (AC2-AC8): everything in memory, nothing written.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NewSubPage:
    """One sub-page :func:`compute_apply` has fully rendered, not yet written."""

    uid: str
    name: str
    description: str
    group_key: str
    path: Path
    text: str
    unit_ids: tuple[str, ...]
    #: Subset of `unit_ids` placed VERBATIM (disposition `child`) -- the ones
    #: a post-write check can assert appear byte-for-byte in the written
    #: body. Excludes merge-feeder unit ids, whose own text is never written
    #: verbatim (the model's merged text replaces them).
    child_unit_ids: tuple[str, ...]
    merge_group: str | None


@dataclass(frozen=True)
class MergeAccounting:
    """One merge group's originals, recorded for the ledger (AC9)."""

    group: str
    destination_uid: str
    unit_ids: tuple[str, ...]
    unit_hashes: tuple[str, ...]


@dataclass(frozen=True)
class NewStandalonePage:
    """One ``standalone:<group>`` page, fully rendered and not yet written
    (issue athenaeum#2548 AC5).

    A sibling of :class:`NewSubPage` with ONE structural difference, which
    is the whole point of the action: it carries no ``parent:`` key, no
    breadcrumb and no ``related`` row, so it has no relation to the source
    page at all.
    """

    uid: str
    name: str
    description: str
    group_key: str
    path: Path
    text: str
    unit_ids: tuple[str, ...]
    #: The exact section text written for each unit, AFTER any footnote
    #: renumbering and any AC3 relocation marker -- what a post-write check
    #: can assert appears byte-for-byte in the written body.
    inserted_texts: tuple[str, ...]


@dataclass(frozen=True)
class TargetPageEdit:
    """One EXISTING page receiving moved units (issue athenaeum#2548 AC1), or
    an alias (AC12), computed in full and not yet written."""

    uid: str
    name: str
    path: Path
    #: The target's RAW on-disk bytes before the edit -- the ledger's
    #: ``pre_blob_id`` source, and what :func:`write_apply` restores if a
    #: LATER write in the same apply fails. Raw, never a re-render, for the
    #: reason :attr:`ComputedApply.parent_pre_text` documents.
    pre_text: str
    text: str
    pre_content_hash: str
    unit_ids: tuple[str, ...]
    inserted_texts: tuple[str, ...]
    #: ``True`` when the edit pushed the target over
    #: ``librarian.page_size_threshold_chars`` and it was flagged
    #: ``needs_split`` (AC4). Never a refusal.
    needs_split_flagged: bool = False
    #: The target's storage version, read BEFORE :attr:`pre_text`; :func:`write_apply`
    #: writes the edit with ``expect=version`` so a concurrent change is a conflict, not a
    #: lost update. ``None`` only for an edit built by hand.
    version: str | None = None


@dataclass(frozen=True)
class Attachment:
    """One ``attach`` / ``attach-self-under`` relation to set (issue
    athenaeum#2548 AC6), through
    :func:`athenaeum.page_relations.set_relation` with ``via="attach"``."""

    child_uid: str
    parent_uid: str
    action: str
    via: str = "attach"


@dataclass(frozen=True)
class AliasMove:
    """One alias moving off the parent and onto *target_uid* (issue
    athenaeum#2548 AC12). Only ever present when the plan LISTS it."""

    alias: str
    target_uid: str


@dataclass
class ComputedApply:
    """Everything :func:`write_apply` needs to write, computed in full
    before any file on disk is touched."""

    issues: tuple[PlanIssue, ...] = ()
    parent_path: Path | None = None
    #: The parent page's pre-image as its RAW on-disk bytes, never a
    #: re-render of the parsed frontmatter (issue athenaeum#2541). The ONLY
    #: consumer is the ``pre_blob_id`` field of the AC9 ledger record, and
    #: that id is what an undo looks up with ``git cat-file blob`` -- so it
    #: has to name bytes git actually holds. A re-render does not: it
    #: normalises the page, and a page whose frontmatter is followed by no
    #: blank line (6.0% of a seeded 600-page sample of a real 26,660-page
    #: wiki) re-renders to bytes that were never written anywhere, naming a
    #: blob that does not exist and degrading an undoable apply to a queued
    #: decision item.
    parent_pre_text: str = ""
    parent_text: str = ""
    sub_pages: tuple[NewSubPage, ...] = ()
    merges: tuple[MergeAccounting, ...] = ()
    parent_unit_ids: tuple[str, ...] = ()
    #: Cross-page outputs (issue athenaeum#2548). All four are empty for a
    #: structure-only plan, and for a cross-page plan applied under the
    #: ``approve-structure-only`` verdict (which downgrades every
    #: cross-page disposition to ``parent`` and drops every page action --
    #: see :func:`compute_apply`).
    standalone_pages: tuple[NewStandalonePage, ...] = ()
    targets: tuple[TargetPageEdit, ...] = ()
    attachments: tuple[Attachment, ...] = ()
    alias_moves: tuple[AliasMove, ...] = ()
    #: What the plan asks for and this apply will leave out, said before anything is
    #: written. Unlike :attr:`issues` it refuses nothing.
    notes: tuple[PlanIssue, ...] = ()
    #: Ids of the new sub-pages and shared pages that went to a private place.
    unlisted_uids: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.issues


def _unit_hash(unit_id: str) -> str:
    _ordinal, _sep, digest = unit_id.partition("-")
    return digest


def compute_apply(
    *,
    plan: RecompilePlan,
    segment: SegmentResult,
    page_meta: Mapping[str, Any],
    page_body: str,
    page_text: str,
    page_path: Path,
    store: StorageFacade,
    today: str,
    config: dict[str, Any] | None,
    client: Any,
    usage: TokenUsage | None,
    index: EntityIndex | None = None,
    plan_id: str = "",
    structure_only: bool = False,
    location: str | None = None,
) -> ComputedApply:
    """Validate *plan* against the LIVE page a second time and build every
    output page in memory (AC2-AC8).

    **Never trusts an already-``valid`` plan blindly.** A
    :class:`~athenaeum.page_recompile_plan.RecompilePlan` is a plain
    dataclass a caller (or a malformed ledger record) can construct directly
    with ``issues=()``/``valid`` true without ever going through
    :func:`~athenaeum.page_recompile_plan.validate_plan`'s own checks. This
    function re-derives conservation from :attr:`RecompilePlan.dispositions`
    itself (AC5/AC8) rather than reading :attr:`RecompilePlan.valid` and
    moving on -- the SAME "the model's say-so is not evidence" posture
    :mod:`athenaeum.page_recompile_plan` already applies to ``duplicate``.

    *page_text* is the page's RAW bytes as read from disk, passed in rather
    than reconstructed from *page_meta* + *page_body*, and carried straight
    through to :attr:`ComputedApply.parent_pre_text` -- see that field for
    why the difference is load-bearing (issue athenaeum#2541).

    Returns a :class:`ComputedApply` with ``issues`` populated and nothing
    else meaningful when any check fails -- the caller never writes in that
    case.

    *index* resolves a ``move``/``attach`` uid to a live page and a
    ``standalone`` name to an existing one (issue athenaeum#2548). Omitted,
    every cross-page target is unresolvable, which makes a cross-page plan
    refuse rather than silently apply as if it had no targets -- the same
    safe-posture default :func:`athenaeum.page_recompile_plan.validate_plan`
    takes for its own ``known_uids``.

    *structure_only* (AC9) is the ``approve-structure-only`` verdict: every
    ``move``/``standalone`` disposition is downgraded to ``parent`` and
    every page action is dropped, so the structure-only part of a cross-page
    plan is applied and the other units are left on the parent. It is a
    DOWNGRADE, never an upgrade -- it can only ever write less than the
    plan says.
    """
    # The knowledge root is the default wiki's parent whichever wiki is meant, so a surface
    # location and the default wiki read the same root (athenaeum#3919).
    knowledge_root = store.directory("wiki").parent
    reader_config = config  # a local, so `config` is not itself handed to the seam call
    issues: list[PlanIssue] = []
    notes: list[PlanIssue] = []
    private_shared: list[str] = []

    def _public(name: str, uid: str) -> str:
        """*name* as the new page *uid* may have it (athenaeum#4000); empty when a detector
        failed, which is then an issue of the plan."""
        try:
            return public_name(
                name,
                page_id=uid,
                store=store,
                config=config if config is not None else store_config(store),
                page_type=None,
                location=location,
            ).name
        except UndecidedText as exc:
            issues.append(PlanIssue("name-not-checked", str(exc)))
            return ""

    def _new_page_root(entity_type: str, entity: WikiEntity) -> Path | None:
        """Surface a new page of *entity_type* is written to (athenaeum#2618);
        a non-indexed surface is refused as a plan issue. Also applies the
        surface's ``opaque_filenames`` choice to *entity* (athenaeum#3077)."""
        # The destination resolves against *store* as the knowledge root (athenaeum#3919).
        try:
            dest = destination_for_new_entity(entity, config, store, entity_type=entity_type)
            # athenaeum#3174: a name the vault already holds is an update
            # there; the lookup runs in the vault only.
            if vault_page_exists(
                dest, entity.name, reader=content_reader_for(knowledge_root, reader_config)
            ):
                issues.append(
                    PlanIssue(
                        "vault-page-exists",
                        "a page with this name is already in a private store",
                    )
                )
                return None
            return dest.root
        except SurfaceNotIndexedError as exc:
            issues.append(PlanIssue("surface-not-indexed", str(exc)))
            return None
        except ReadOnlySurfaceError as exc:
            issues.append(PlanIssue("read-only-surface", str(exc)))
            return None

    def _holds_relations(root: Path) -> bool:
        """Whether a page under *root* may be named on a page of the wiki."""
        return in_the_pages_that_are_read(store, config, root, location=location)

    units_by_id = {unit.unit_id: unit for unit in segment.units}
    groups_by_key = {group.key: group for group in plan.groups}
    merges_by_group = {merge.group: merge for merge in plan.merges}

    if structure_only:
        # AC9: the structure-only PART of this plan. Units routed off the
        # page entirely stay where they are; every page-level action is
        # dropped. Nothing else about the plan changes, so the whole
        # structure-only machinery below runs unmodified -- this is the one
        # and only place the verdict has an effect.
        downgraded: list[tuple[str, str]] = []
        for unit_id, disposition in plan.dispositions:
            verb, _argument = split_disposition(disposition)
            # `shared` routes off the page onto a NEW page exactly as `move`
            # and `standalone` do (issue athenaeum#2589 AC1), so it is
            # downgraded alongside them.
            if verb in ("move", "standalone", SHARED_VERB):
                downgraded.append((unit_id, "parent"))
            else:
                downgraded.append((unit_id, disposition))
        plan = dataclasses_replace(plan, dispositions=tuple(downgraded), page_actions=())

    # Issue athenaeum#2589 AC2: the page-type schema config declares which
    # page type, if any, holds shared content. Empty (nothing declared) is
    # the mechanism being OFF -- every `shared:<group>` disposition is
    # downgraded to `child:<group>` below, so behaviour is
    # unchanged from before this feature existed.
    shared_content_page_type = resolve_shared_content_page_type(config)

    effective: list[tuple[str, str]] = []
    for unit_id, disposition in plan.dispositions:
        verb, argument = split_disposition(disposition)
        if verb == SHARED_VERB and not shared_content_page_type:
            # AC2: nothing declared -- treated as `child:<g>`: the plan is
            # "re-planned without" its shared groups rather than refused
            # outright. The unit stays on the recompiled page; nothing is lost.
            effective.append((unit_id, f"child:{argument}"))
        else:
            effective.append((unit_id, disposition))

    parent_unit_ids: list[str] = []
    group_order: list[str] = []
    group_items: dict[str, list[tuple[str, str]]] = {}
    duplicate_units: dict[str, str] = {}
    move_order: list[str] = []
    move_items: dict[str, list[str]] = {}
    standalone_order: list[str] = []
    standalone_items: dict[str, list[str]] = {}
    shared_order: list[str] = []
    shared_items: dict[str, list[str]] = {}
    for unit_id, disposition in effective:
        verb, argument = split_disposition(disposition)
        if unit_id not in units_by_id:
            issues.append(PlanIssue("unknown-unit", unit_id))
            continue
        if verb == "parent":
            parent_unit_ids.append(unit_id)
        elif verb in ("child", "merge"):
            if argument not in group_order:
                group_order.append(argument)
            group_items.setdefault(argument, []).append((verb, unit_id))
        elif verb == "duplicate":
            duplicate_units[unit_id] = argument
        elif verb == SHARED_VERB:
            # Issue athenaeum#2589 AC1. Only reachable when
            # `shared_content_page_type` is set -- see the downgrade above.
            if argument not in shared_order:
                shared_order.append(argument)
            shared_items.setdefault(argument, []).append(unit_id)
        elif verb == "move":
            # Issue athenaeum#2548 AC1. Ordered by FIRST appearance, so the
            # write order over targets is page order and therefore
            # reproducible.
            if argument not in move_order:
                move_order.append(argument)
            move_items.setdefault(argument, []).append(unit_id)
        elif verb == "standalone":
            # Issue athenaeum#2548 AC5.
            if argument not in standalone_order:
                standalone_order.append(argument)
            standalone_items.setdefault(argument, []).append(unit_id)
        else:
            # Nothing else is a per-unit disposition: `attach` /
            # `attach-self-under` are PAGE actions, and any other verb
            # means something upstream is broken.
            issues.append(PlanIssue("unsupported-disposition", disposition))
    if issues:
        return ComputedApply(issues=tuple(issues))

    # AC5/AC8: conservation, bucketed so a unit fed into a merge is
    # accounted for in ITS OWN bucket rather than also being expected
    # verbatim somewhere else.
    assigned: dict[str, list[str]] = {}
    if parent_unit_ids:
        assigned["parent"] = list(parent_unit_ids)
    for group_key, items in group_items.items():
        child_ids = [u for v, u in items if v == "child"]
        merge_ids = [u for v, u in items if v == "merge"]
        if child_ids:
            assigned[f"child:{group_key}"] = child_ids
        if merge_ids:
            assigned[f"merge:{group_key}"] = merge_ids
    for unit_id in duplicate_units:
        assigned[f"duplicate:{unit_id}"] = [unit_id]
    # AC10 of issue athenaeum#2548: the conservation check covers move
    # targets and standalone pages too -- each destination is its own
    # bucket, so a unit routed to one is accounted for exactly where it
    # lands and nowhere else.
    for target_uid, moved_ids in move_items.items():
        assigned[f"move:{target_uid}"] = list(moved_ids)
    for group_key, standalone_ids in standalone_items.items():
        assigned[f"standalone:{group_key}"] = list(standalone_ids)
    # Issue athenaeum#2589 AC1: a shared-content group is its own bucket too.
    for group_key, shared_ids in shared_items.items():
        assigned[f"shared:{group_key}"] = list(shared_ids)

    conservation = check_conservation([u.unit_id for u in segment.units], assigned)
    for unit_id in conservation.missing:
        issues.append(PlanIssue("unit-not-accounted-for", unit_id))
    for unit_id in conservation.duplicated:
        issues.append(PlanIssue("unit-accounted-for-twice", unit_id))
    if issues:
        return ComputedApply(issues=tuple(issues))

    for unit_id, target_id in duplicate_units.items():
        this = units_by_id.get(unit_id)
        other = units_by_id.get(target_id)
        if other is None:
            issues.append(PlanIssue("unknown-unit", target_id))
        elif this is not None and normalise_unit_text(this.text) != normalise_unit_text(other.text):
            issues.append(PlanIssue("duplicate-text-mismatch", unit_id))
    if issues:
        return ComputedApply(issues=tuple(issues))

    # A plan made before the page's type or rule was private is not applied either.
    if belongs_in_a_private_place(store, config, page_meta, location=location):
        return ComputedApply(issues=(PlanIssue(PRIVATE_PLACE_REASON, PRIVATE_PLACE_HINT),))

    # AC7: merge-section validation.
    original_definitions = parse_footnote_definitions(page_body)
    merge_sections: dict[str, MergedSection] = {}
    for group_key, items in group_items.items():
        merge_ids = [u for v, u in items if v == "merge"]
        if not merge_ids:
            continue
        section = merges_by_group.get(group_key)
        if section is None:
            issues.append(PlanIssue("merge-group-missing", group_key))
            continue
        if tuple(sorted(section.unit_ids)) != tuple(sorted(merge_ids)):
            issues.append(PlanIssue("merge-group-mismatch", group_key))
            continue
        feeder_units = [units_by_id[u] for u in merge_ids]
        required_labels = {label for u in feeder_units for label in u.footnote_labels}
        merged_labels = {m.group(1) for m in INLINE_MARKER_RE.finditer(section.text)}
        for label in sorted(required_labels - merged_labels):
            issues.append(PlanIssue("merge-dropped-citation", label))
        for label in sorted(required_labels):
            if label not in original_definitions:
                issues.append(PlanIssue("merge-dangling-citation", label))
        total_len = sum(len(u.text) for u in feeder_units)
        if len(section.text) > total_len:
            issues.append(PlanIssue("merge-too-long", group_key))
        merge_sections[group_key] = section
    if issues:
        return ComputedApply(issues=tuple(issues))

    # AC7(d): a verify call, driven through the SAME `verify_summary` seam
    # the planner uses -- the merged text stands in for a "summary" and its
    # feeder units stand in for the "segment" being summarised, so the exact
    # citation-support check already built for AC9 of athenaeum#2537 applies
    # unchanged rather than being re-implemented here.
    for group_key, section in merge_sections.items():
        merge_ids = [u for v, u in group_items[group_key] if v == "merge"]
        feeder_units_tuple = tuple(units_by_id[u] for u in merge_ids)
        if client is None:
            issues.append(PlanIssue("merge-verify-unavailable", group_key))
            continue
        fake_plan = RecompilePlan(
            uid=plan.uid,
            content_hash=plan.content_hash,
            dispositions=(),
            groups=(),
            merges=(),
            page_actions=(),
            summary=section.text,
            scope=plan.scope,
            issues=(),
            verified=None,
        )
        fake_segment = SegmentResult(units=feeder_units_tuple, footnote_block="")
        verified_plan = verify_summary(fake_plan, fake_segment, client, config=config, usage=usage)
        if verified_plan.verified is not True:
            issues.append(PlanIssue("merge-unverified", group_key))
    if issues:
        return ComputedApply(issues=tuple(issues))

    # AC3: the parent must keep a configurable minimum of cited prose.
    summary_block = plan.summary.strip()
    parent_units_text = _join_units(units_by_id[u].text for u in parent_unit_ids)
    prose_chars = len(summary_block) + len(parent_units_text.strip())
    min_parent_chars = resolve_page_recompile_min_parent_chars(config)
    if prose_chars < min_parent_chars:
        issues.append(PlanIssue("parent-too-thin", str(prose_chars)))
    if issues:
        return ComputedApply(issues=tuple(issues))

    # AC3 (nesting invariant, mirrors page_relations.set_relation's own
    # third-level refusal): a page that is ITSELF a child cannot also
    # become a parent.
    existing_relations = read_relations(page_meta)
    if existing_relations.parent is not None:
        issues.append(PlanIssue("page-already-has-parent", existing_relations.parent.uid))
        return ComputedApply(issues=tuple(issues))

    parent_uid = str(page_meta.get("uid") or plan.uid)
    parent_name = str(page_meta.get("name") or parent_uid)
    parent_type = str(page_meta.get("type") or "")
    labels = labels_of(config)
    parent_access = str(
        page_meta.get("access") or (labels.unlabelled if labels is not None else "internal")
    )
    raw_tags = page_meta.get("tags")
    parent_tags = list(raw_tags) if isinstance(raw_tags, list) else []
    # A label key other than `access` goes on a new page before its place is chosen, so
    # that a privacy rule for whole pages sees it (athenaeum#4490).
    parent_label = (
        (labels.key, page_meta[labels.key])
        if labels is not None and labels.key != "access" and labels.key in page_meta
        else None
    )

    # AC4: new sub-pages, named "<Parent name> (<Sub-topic>)", inheriting
    # access/tags/coordinates -- never wider access than the parent, which
    # holds by construction since access is copied, not derived.
    sub_pages: list[NewSubPage] = []
    _rejected_raw = page_meta.get("merge_rejected_with")
    parent_rejections = [str(r) for r in _rejected_raw] if isinstance(_rejected_raw, list) else []
    merge_accounting: list[MergeAccounting] = []
    for group_key in group_order:
        items = group_items[group_key]
        section = merge_sections.get(group_key)
        group: PlanGroup | None = groups_by_key.get(group_key)
        texts: list[str] = []
        unit_ids: list[str] = []
        child_unit_ids: list[str] = []
        merge_inserted = False
        for verb, unit_id in items:
            if verb == "child":
                texts.append(renormalise_heading(units_by_id[unit_id].text))
                unit_ids.append(unit_id)
                child_unit_ids.append(unit_id)
            elif verb == "merge":
                if not merge_inserted and section is not None:
                    texts.append(section.text)
                    merge_inserted = True
                unit_ids.append(unit_id)
        body_core = _join_units(texts)

        label_pairs: list[tuple[str, str]] = [
            (label, original_definitions.get(label, ""))
            for unit_id in unit_ids
            for label in units_by_id[unit_id].footnote_labels
        ]
        if section is not None:
            label_pairs.extend(
                (m.group(1), original_definitions.get(m.group(1), ""))
                for m in INLINE_MARKER_RE.finditer(section.text)
            )
        collision = _first_colliding_label(label_pairs)
        if collision is not None:
            sub_name_for_issue = group.name if group is not None else group_key
            issues.append(
                PlanIssue("footnote-label-collision", f"{collision} on {sub_name_for_issue}")
            )
            continue
        label_set = {label for label, _ in label_pairs}
        footnotes = _render_footnote_block(label_set, original_definitions)
        body_with_footnotes = _join_units([body_core, footnotes])

        sub_uid = generate_uid()
        sub_name_part = group.name if group is not None else group_key
        sub_name = _public(f"{parent_name} ({sub_name_part})", sub_uid)
        if not sub_name:
            continue
        description = group.description if group is not None else ""
        body_with_breadcrumb = apply_breadcrumb(body_with_footnotes, parent_uid, parent_name)

        entity = WikiEntity(
            uid=sub_uid,
            type=parent_type,
            name=sub_name,
            access=parent_access,
            tags=list(parent_tags),
            related=[],
            created=today,
            updated=today,
            body=body_with_breadcrumb,
            source=f"page-recompile-apply:{parent_uid}:{today}",
            # AC4: inherit the dimension-registry "coordinates" too --
            # provenance_scope/claimed_scope/subject -- same posture as
            # access/tags above.
            provenance_scope=_str_field(page_meta, "provenance_scope"),
            claimed_scope=_str_field(page_meta, "claimed_scope"),
            subject=_str_field(page_meta, "subject"),
            page_label=parent_label,
        )
        # AC4: the child's `parent:` link (page_relations.py's new-shape
        # relation, via="split") -- WikiEntity itself carries no `parent`
        # field, so it is spliced into the rendered frontmatter the same
        # way every other post-render frontmatter edit in this module works.
        rendered = entity.render()
        sub_meta, sub_body = parse_frontmatter(rendered)
        sub_meta["parent"] = parent_uid
        # Issue athenaeum#2651: a never-merge ruling is per claim, not per
        # file, so every sub-page inherits each ``merge_rejected_with`` entry
        # the parent holds -- via the same carry helper a fold uses.
        sub_meta = add_merge_rejected_with_to_frontmatter(sub_meta, parent_rejections)
        sub_text = render_frontmatter(sub_meta) + "\n" + sub_body

        sub_root = _new_page_root(entity.type, entity)
        if sub_root is None:
            continue
        sub_pages.append(
            NewSubPage(
                uid=sub_uid,
                name=sub_name,
                description=description,
                group_key=group_key,
                path=sub_root / entity.filename,
                text=sub_text,
                unit_ids=tuple(unit_ids),
                child_unit_ids=tuple(child_unit_ids),
                merge_group=group_key if section is not None else None,
            )
        )
        if section is not None:
            merge_unit_ids = tuple(u for v, u in items if v == "merge")
            merge_accounting.append(
                MergeAccounting(
                    group=group_key,
                    destination_uid=sub_uid,
                    unit_ids=merge_unit_ids,
                    unit_hashes=tuple(_unit_hash(u) for u in merge_unit_ids),
                )
            )
    if issues:
        return ComputedApply(issues=tuple(issues))

    # -----------------------------------------------------------------
    # Issue athenaeum#2548: standalone pages (AC5), move targets
    # (AC1-AC4), page actions (AC6/AC7) and alias moves (AC12).
    # -----------------------------------------------------------------
    threshold_chars = resolve_page_size_threshold_chars(config)
    standalone_pages: list[NewStandalonePage] = []
    if standalone_order:
        declared_types = _declared_types(store, location=location)
        for group_key in standalone_order:
            group = groups_by_key.get(group_key)
            name = (group.name if group is not None else "").strip()
            if not name:
                issues.append(PlanIssue("standalone-missing-name", group_key))
                continue
            # AC5: a name that already resolves is a MOVE, and the planner
            # (`page_recompile_plan.resolve_standalone_groups`) converts it
            # before the plan is recorded. Reaching here means the plan an
            # operator APPROVED said "create a new page" over a name that
            # now resolves -- refused, never silently converted, because
            # converting would apply something they did not approve.
            if index is not None and index.lookup(name) is not None:
                issues.append(PlanIssue("standalone-name-already-exists", name))
                continue
            if parent_type and parent_type not in declared_types:
                issues.append(PlanIssue("standalone-type-not-declared", parent_type))
                continue
            built = _build_relocated_body(
                unit_ids=standalone_items[group_key],
                units_by_id=units_by_id,
                source_definitions=original_definitions,
                destination_body="",
                source_name=parent_name,
                source_uid=parent_uid,
                plan_id=plan_id,
            )
            new_uid = generate_uid()
            name = _public(name, new_uid)
            if not name:
                continue
            entity = WikiEntity(
                uid=new_uid,
                type=parent_type,
                name=name,
                access=parent_access,
                tags=list(parent_tags),
                related=[],
                created=today,
                updated=today,
                # AC5: no relation to the source page -- no `parent:` key,
                # no breadcrumb, no `related` row. That absence IS the
                # action: a standalone page is not a child.
                # `lstrip` because `_insert_relocated`'s empty-destination
                # branch separates the incoming section from what was there
                # before -- and on a brand-new page there was nothing, so
                # the separator would render as a blank first line.
                body=_insert_relocated("", built.section, built.definitions).lstrip("\n"),
                source=f"page-recompile-standalone:{parent_uid}:{today}",
                provenance_scope=_str_field(page_meta, "provenance_scope"),
                claimed_scope=_str_field(page_meta, "claimed_scope"),
                subject=_str_field(page_meta, "subject"),
                page_label=parent_label,
            )
            rendered = entity.render()
            schema_issue = _schema_validation_issue(rendered, declared_types, name)
            if schema_issue is not None:
                issues.append(schema_issue)
                continue
            standalone_root = _new_page_root(entity.type, entity)
            if standalone_root is None:
                continue
            standalone_pages.append(
                NewStandalonePage(
                    uid=entity.uid,
                    name=name,
                    description=group.description if group is not None else "",
                    group_key=group_key,
                    path=standalone_root / entity.filename,
                    text=rendered,
                    unit_ids=tuple(standalone_items[group_key]),
                    inserted_texts=built.inserted_texts,
                )
            )

    target_edits: dict[str, TargetPageEdit] = {}
    for target_uid in move_order:
        target_path = index.get_by_uid(target_uid) if index is not None else None
        if target_path is None:
            issues.append(PlanIssue("move-target-missing", target_uid))
            continue
        if target_uid == parent_uid:
            issues.append(PlanIssue("move-target-is-the-source-page", target_uid))
            continue
        try:
            target_text, target_version = _read_page_versioned(target_path)
        except AccessDenied:
            raise
        except (OSError, UnicodeDecodeError):
            issues.append(PlanIssue("move-target-unreadable", target_uid))
            continue
        target_meta, target_body = parse_frontmatter(target_text)
        if not isinstance(target_meta, dict):
            issues.append(PlanIssue("move-target-frontmatter-not-a-mapping", target_uid))
            continue
        if is_inactive_relation_target(target_meta):
            issues.append(PlanIssue("move-target-inactive", target_uid))
            continue
        # AC2: a HARD refusal, with no write, never a warning.
        widening = access_widening_reason(page_meta, target_meta, labels_of(config))
        if widening:
            issues.append(PlanIssue("move-target-access-wider", f"{target_uid}: {widening}"))
            continue
        built = _build_relocated_body(
            unit_ids=move_items[target_uid],
            units_by_id=units_by_id,
            source_definitions=original_definitions,
            destination_body=target_body,
            source_name=parent_name,
            source_uid=parent_uid,
            plan_id=plan_id,
        )
        new_target_body = _insert_relocated(target_body, built.section, built.definitions)
        # AC1: the target's frontmatter IDENTITY is unchanged -- `updated`
        # is bookkeeping (and the same bump `page_decompose._bump_and_render`
        # makes when it attaches a fact to a target), `needs_split` is AC4.
        new_target_meta: dict[str, Any] = dict(target_meta)
        new_target_meta["updated"] = today
        over_threshold = len(new_target_body) > threshold_chars
        if over_threshold:
            # AC4: flagged, and therefore a candidate on the next scan. The
            # move is NOT refused for size.
            new_target_meta["needs_split"] = True
        target_edits[target_uid] = TargetPageEdit(
            uid=target_uid,
            name=str(target_meta.get("name") or target_uid),
            path=target_path,
            pre_text=target_text,
            text=render_frontmatter(new_target_meta) + "\n" + new_target_body,
            pre_content_hash=page_content_hash(target_body),
            unit_ids=tuple(move_items[target_uid]),
            inserted_texts=built.inserted_texts,
            needs_split_flagged=over_threshold,
            version=target_version,
        )
    if issues:
        return ComputedApply(issues=tuple(issues))

    # AC6/AC7/AC12: page-level actions.
    index_map = _index_pages_by_uid(store, config, location=location)
    prospective_children = {
        parent_uid: [c.uid for c in existing_relations.children] + [sp.uid for sp in sub_pages]
    }
    attachments: list[Attachment] = []
    alias_moves: list[AliasMove] = []
    raw_parent_aliases = page_meta.get("aliases")
    parent_aliases = (
        [a for a in raw_parent_aliases if isinstance(a, str)]
        if isinstance(raw_parent_aliases, list)
        else []
    )
    for action in plan.page_actions:
        pair = parse_alias_move(action)
        if pair is not None:
            alias_target_uid, alias_text = pair
            if alias_text not in parent_aliases:
                issues.append(PlanIssue("alias-move-alias-not-on-the-page", alias_text))
                continue
            if alias_target_uid not in index_map:
                issues.append(PlanIssue("alias-move-target-missing", alias_target_uid))
                continue
            alias_target_meta = _read_meta(index_map[alias_target_uid])
            if is_inactive_relation_target(alias_target_meta):
                issues.append(PlanIssue("alias-move-target-inactive", alias_target_uid))
                continue
            alias_widening = access_widening_reason(page_meta, alias_target_meta, labels_of(config))
            if alias_widening:
                issues.append(
                    PlanIssue(
                        "alias-move-target-access-wider",
                        f"{alias_target_uid}: {alias_widening}",
                    )
                )
                continue
            alias_moves.append(AliasMove(alias=alias_text, target_uid=alias_target_uid))
            continue
        if parse_shared_subject(action) is not None:
            # Issue athenaeum#2589 AC1: consumed by the shared-content
            # block below, which re-reads `plan.page_actions` itself for
            # each shared group -- never a page-level action
            # `_attachment_issues` (or `PAGE_ACTIONS`) understands.
            continue
        verb, argument = split_disposition(action)
        if verb not in PAGE_ACTIONS or not argument:
            issues.append(PlanIssue("unknown-page-action", action))
            continue
        if verb == "attach":
            child_uid, attach_parent_uid = argument, parent_uid
        else:  # attach-self-under
            child_uid, attach_parent_uid = parent_uid, argument
        attach_issues = _attachment_issues(
            index_map,
            child_uid=child_uid,
            parent_uid=attach_parent_uid,
            prospective_children=prospective_children,
        )
        if attach_issues:
            issues.extend(attach_issues)
            continue
        attachments.append(
            Attachment(child_uid=child_uid, parent_uid=attach_parent_uid, action=action)
        )
    if issues:
        return ComputedApply(issues=tuple(issues))

    # -----------------------------------------------------------------
    # Issue athenaeum#2589 AC1/AC2/AC4: shared-content pages. `shared_order`
    # is non-empty ONLY when `shared_content_page_type` is set -- the
    # `effective` loop above downgrades every `shared:<group>` disposition
    # to `child:<group>` otherwise, so there is nothing to reach here (AC2).
    # -----------------------------------------------------------------
    if shared_order:
        shared_declared_types = _declared_types(store, location=location)
        # Issue athenaeum#2589 (Seer finding on PR athenaeum#2640): the
        # per-subject pre-check below reads each subject's relation off
        # `index_map` -- the on-disk snapshot taken before ANY write in
        # this apply -- which is exactly right for a subject's EXISTING
        # parent/children, but blind to a PROSPECTIVE one a group earlier
        # in this SAME loop just decided to give it. Without this map, two
        # shared groups in one plan naming the same subject uid both pass
        # this pre-check (disk still shows the subject parentless for
        # both), so a second `set_relation` call for it is only caught
        # later, in `write_apply`'s attach loop, as a soft `attach-refused`
        # post-write issue with `ok` left `True` -- a shared page minted
        # on disk with no link to the subject it claimed to be about, and
        # nothing in the top-level outcome saying so. Tracked and checked
        # here instead, mirroring `_attachment_issues`'s own
        # `prospective_children` parameter (which does the identical job
        # for the recompiled parent's own new sub-pages): a subject a
        # LATER group tries to claim, after an EARLIER group in this same
        # loop already claimed it, is refused up front -- the whole plan
        # is rejected before anything is written, not silently
        # part-applied.
        claimed_by_shared_group: dict[str, str] = {}
        for group_key in shared_order:
            group = groups_by_key.get(group_key)
            name = (group.name if group is not None else "").strip()
            if not name:
                issues.append(PlanIssue("shared-missing-name", group_key))
                continue
            if index is not None and index.lookup(name) is not None:
                issues.append(PlanIssue("shared-name-already-exists", name))
                continue
            if shared_content_page_type not in shared_declared_types:
                issues.append(PlanIssue("shared-type-not-declared", shared_content_page_type))
                continue

            # AC1: who the page concerns -- named by one `shared-subject:
            # <group>:<uid>` page action per subject, never inferred.
            subject_uids: list[str] = []
            for action in plan.page_actions:
                pair = parse_shared_subject(action)
                if pair is None:
                    continue
                action_group, subject_uid = pair
                if action_group == group_key and subject_uid not in subject_uids:
                    subject_uids.append(subject_uid)
            # AC4: content concerning only ONE subject never reaches a
            # shared page -- refused here, not silently routed. A plan
            # author names a lone subject with `move:<uid>` instead, which
            # stays on that subject's own page exactly as it always has.
            if len(subject_uids) < 2:
                issues.append(PlanIssue("shared-group-too-few-subjects", group_key))
                continue

            # Every reason `page_relations.set_relation` would refuse a
            # link, pre-checked -- the same discipline `_attachment_issues`
            # applies to `attach`/`attach-self-under` above. The new shared
            # page itself can never be the refusal: it does not exist on
            # disk yet, so it has no parent of its own and forms no cycle.
            subject_issue: PlanIssue | None = None
            for subject_uid in subject_uids:
                claimed_by = claimed_by_shared_group.get(subject_uid)
                if claimed_by is not None and claimed_by != group_key:
                    subject_issue = PlanIssue(
                        "shared-subject-claimed-by-another-group",
                        f"{subject_uid} (already claimed by {claimed_by})",
                    )
                    break
                subject_path = index_map.get(subject_uid)
                if subject_path is None:
                    subject_issue = PlanIssue("shared-subject-missing", subject_uid)
                    break
                subject_meta = _read_meta(subject_path)
                if is_inactive_relation_target(subject_meta):
                    subject_issue = PlanIssue("shared-subject-inactive", subject_uid)
                    break
                subject_rel = read_relations(subject_meta)
                if subject_rel.parent is not None:
                    subject_issue = PlanIssue("shared-subject-already-has-a-parent", subject_uid)
                    break
                if subject_rel.children:
                    subject_issue = PlanIssue("shared-subject-would-nest-three-levels", subject_uid)
                    break
            if subject_issue is not None:
                issues.append(subject_issue)
                continue
            for subject_uid in subject_uids:
                claimed_by_shared_group[subject_uid] = group_key

            built = _build_relocated_body(
                unit_ids=shared_items[group_key],
                units_by_id=units_by_id,
                source_definitions=original_definitions,
                destination_body="",
                source_name=parent_name,
                source_uid=parent_uid,
                plan_id=plan_id,
            )
            new_uid = generate_uid()
            name = _public(name, new_uid)
            if not name:
                continue
            entity = WikiEntity(
                uid=new_uid,
                type=shared_content_page_type,
                name=name,
                access=parent_access,
                tags=list(parent_tags),
                related=[],
                created=today,
                updated=today,
                # No relation written here -- `related`/`parent:` land
                # through `page_relations.set_relation` below, via the
                # `attachments` list, AFTER this page is on disk.
                body=_insert_relocated("", built.section, built.definitions).lstrip("\n"),
                source=f"page-recompile-shared:{parent_uid}:{today}",
                provenance_scope=_str_field(page_meta, "provenance_scope"),
                claimed_scope=_str_field(page_meta, "claimed_scope"),
                subject=_str_field(page_meta, "subject"),
                page_label=parent_label,
            )
            rendered = entity.render()
            schema_issue = _schema_validation_issue(rendered, shared_declared_types, name)
            if schema_issue is not None:
                issues.append(schema_issue)
                continue
            # Reusing `NewStandalonePage`/`standalone_pages` as the write
            # vehicle rather than a dedicated dataclass: the two shapes are
            # identical (a brand-new, fully-rendered page with no relation
            # of its own baked into its body), and `write_apply` already
            # writes every entry in this list generically.
            standalone_root = _new_page_root(entity.type, entity)
            if standalone_root is None:
                continue
            standalone_pages.append(
                NewStandalonePage(
                    uid=entity.uid,
                    name=name,
                    description=group.description if group is not None else "",
                    group_key=group_key,
                    path=standalone_root / entity.filename,
                    text=rendered,
                    unit_ids=tuple(shared_items[group_key]),
                    inserted_texts=built.inserted_texts,
                )
            )
            # A relation is read and written in the wiki and on the indexed surfaces
            # only, so a page routed to a private store gets no link (athenaeum#4535).
            if not _holds_relations(standalone_root):
                private_shared.append(entity.uid)
                notes.append(
                    PlanIssue(
                        "shared-page-not-linked",
                        f"{group_key}: the shared page goes to a private store, so no "
                        "subject page will link to it",
                    )
                )
                continue
            # AC1/AC3: each subject LINKS to the shared page, through the
            # parent/child relation issue athenaeum#2535 shipped --
            # `via="fold"`, one of `page_relations.VALID_VIA`'s four
            # origins. `write_apply` calls `page_relations.set_relation`
            # for every entry in `computed.attachments` generically,
            # honouring each one's own `via`; recall and listings then show
            # the link through the SAME surface issue athenaeum#2538 built
            # for the relation generally (AC3) -- no second rendering path.
            for subject_uid in subject_uids:
                attachments.append(
                    Attachment(
                        child_uid=subject_uid,
                        parent_uid=entity.uid,
                        action=f"shared-subject:{group_key}:{subject_uid}",
                        via="fold",
                    )
                )
    if issues:
        return ComputedApply(issues=tuple(issues))

    # AC12: an alias leaves the parent ONLY when the plan listed it, and it
    # lands on the named target in the same apply.
    moved_aliases = {move.alias for move in alias_moves}
    for move in alias_moves:
        edit = target_edits.get(move.target_uid)
        if edit is None:
            alias_path = index_map[move.target_uid]
            alias_text, alias_version = _read_page_versioned(alias_path)
            alias_meta_raw, alias_body = parse_frontmatter(alias_text)
            alias_meta = dict(alias_meta_raw) if isinstance(alias_meta_raw, dict) else {}
            edit = TargetPageEdit(
                uid=move.target_uid,
                name=str(alias_meta.get("name") or move.target_uid),
                path=alias_path,
                pre_text=alias_text,
                text="",
                pre_content_hash=page_content_hash(alias_body),
                unit_ids=(),
                inserted_texts=(),
                version=alias_version,
            )
            base_meta, base_body = alias_meta, alias_body
        else:
            base_meta_raw, base_body = parse_frontmatter(edit.text)
            base_meta = dict(base_meta_raw) if isinstance(base_meta_raw, dict) else {}
        raw_existing = base_meta.get("aliases")
        existing = (
            [a for a in raw_existing if isinstance(a, str)]
            if isinstance(raw_existing, list)
            else []
        )
        if move.alias not in existing:
            existing.append(move.alias)
        base_meta["aliases"] = existing
        base_meta["updated"] = today
        target_edits[move.target_uid] = dataclasses_replace(
            edit, text=render_frontmatter(base_meta) + "\n" + base_body
        )

    # AC4: new children linked via the page_relations.py writer's shape
    # (`via="split"`), folded together with any pre-existing children in
    # ONE write rather than one `set_relation` call per child -- a repeated
    # double-write per child would rewrite the parent N times with
    # intermediate (not-yet-final) content, breaking the "parent written
    # once, last, with its final body" contract this module (and the
    # retired reactive split, tiers.py:_perform_oversize_page_split,
    # before it) relies on.
    # A sub-page written to a private store is not named on this page: no row, no link,
    # no description. It keeps its own `parent:`.
    listed = [sp for sp in sub_pages if _holds_relations(sp.path.parent)]
    notes.extend(
        PlanIssue(
            "sub-page-not-listed",
            f"{sp.uid} goes to a private store, so its parent does not list it",
        )
        for sp in sub_pages
        if sp not in listed
    )
    new_children = [ChildRef(uid=sp.uid, via="split") for sp in listed]
    all_children = list(existing_relations.children) + new_children
    all_children.sort(key=lambda c: c.uid)
    other_rows = [row for row in _related_rows(page_meta) if not _is_child_relation_row(row)]
    new_related = other_rows + [
        {"uid": c.uid, "role": ROLE_CHILD, "via": c.via} for c in all_children
    ]

    new_by_uid = {sp.uid: sp for sp in sub_pages}
    if existing_relations.children:
        index_map = _index_pages_by_uid(store, config, location=location)
        existing_rows = {
            uid: (name, desc)
            for uid, name, desc in _children_display_rows(
                index_map, list(existing_relations.children)
            )
        }
    else:
        existing_rows = {}
    display_rows: list[tuple[str, str, str]] = []
    for child in all_children:
        if child.uid in new_by_uid:
            sp = new_by_uid[child.uid]
            display_rows.append((sp.uid, sp.name, sp.description))
        else:
            name, desc = existing_rows.get(child.uid, (child.uid, ""))
            display_rows.append((child.uid, name, desc))

    # AC2/AC3: parent body = cited summary lead, then `parent` units
    # verbatim, then the Sub-pages section.
    parent_label_pairs = [
        (label, original_definitions.get(label, ""))
        for u in parent_unit_ids
        for label in units_by_id[u].footnote_labels
    ]
    parent_collision = _first_colliding_label(parent_label_pairs)
    if parent_collision is not None:
        return ComputedApply(
            issues=(PlanIssue("footnote-label-collision", f"{parent_collision} on parent"),)
        )
    parent_footnote_labels = {label for label, _ in parent_label_pairs}
    parent_footnotes = _render_footnote_block(parent_footnote_labels, original_definitions)
    parent_core = _join_units(
        [summary_block + ("\n" if summary_block else ""), parent_units_text, parent_footnotes]
    )
    new_parent_body = apply_sub_pages_section(parent_core, display_rows)

    # AC2: frontmatter byte-identical outside exactly these four keys --
    # plus `aliases`, and then ONLY when the plan listed an alias move
    # (issue athenaeum#2548 AC12).
    new_meta: dict[str, Any] = dict(page_meta)
    new_meta["updated"] = today
    new_meta["description"] = _derive_description(plan.summary)
    if new_related:
        new_meta["related"] = new_related
    else:
        new_meta.pop("related", None)
    # Issue athenaeum#2548 AC7: `needs_split` is re-evaluated only when
    # content actually LEFT the parent. A plan whose only action is
    # `attach-self-under` (every unit stays, no group, no move, no
    # standalone) routes nothing away, so the flag is left exactly as it
    # was -- clearing it would assert a page had been split when it had
    # not, and that flag is what puts the page back on the candidate scan.
    # Issue athenaeum#2589 (Seer finding on PR athenaeum#2640): `shared_order`
    # is content that left the parent too -- it routes to a newly-minted
    # shared page exactly as `standalone_order` does -- so its omission here
    # left a plan whose ONLY cross-page action was `shared:<group>` unable
    # to ever clear a stale `needs_split` flag.
    units_left_the_parent = bool(group_order or move_order or standalone_order or shared_order)
    if units_left_the_parent and len(new_parent_body) <= threshold_chars:
        new_meta.pop("needs_split", None)
    if moved_aliases:
        remaining_aliases = [a for a in parent_aliases if a not in moved_aliases]
        if remaining_aliases:
            new_meta["aliases"] = remaining_aliases
        else:
            new_meta.pop("aliases", None)
    # athenaeum#4490: a pointer on the page stays on it.
    new_parent_body = keep_pointers(parent_core, new_parent_body)
    new_parent_text = render_frontmatter(new_meta) + "\n" + new_parent_body

    return ComputedApply(
        issues=(),
        notes=tuple(notes),
        unlisted_uids=(*(sp.uid for sp in sub_pages if sp not in listed), *private_shared),
        parent_path=page_path,
        # RAW bytes, not `render_frontmatter(page_meta) + "\n" + page_body`
        # (issue athenaeum#2541) -- see ComputedApply.parent_pre_text.
        parent_pre_text=page_text,
        parent_text=new_parent_text,
        sub_pages=tuple(sub_pages),
        merges=tuple(merge_accounting),
        parent_unit_ids=tuple(parent_unit_ids),
        standalone_pages=tuple(standalone_pages),
        targets=tuple(target_edits[uid] for uid in sorted(target_edits)),
        attachments=tuple(attachments),
        alias_moves=tuple(alias_moves),
    )


# ---------------------------------------------------------------------------
# Resolving which plan to apply (AC1), and the orchestrator.
# ---------------------------------------------------------------------------


def _load_plan_for_apply(
    store: StorageFacade,
    *,
    uid: str,
    plan_id: str,
    ledger_path: Path | None,
    location: str | None = None,
) -> tuple[RecompilePlan | None, str, str]:
    """``(plan, resolved_plan_id, error)`` -- the plan AC1's ``--uid``/``--plan``
    names, or ``(None, "", error)``.

    ``--plan <id>`` reads that exact record. ``--uid U`` reads the LAST
    ``valid`` plan record for that uid (the ledger is append-only, so a
    re-planned page's newer record is the current one -- the same rule
    :func:`~athenaeum.page_recompile_plan.find_plan_record` already applies
    per plan id, applied here per uid instead).
    """
    if plan_id:
        record = find_plan_record(plan_id, store, ledger_path=ledger_path, location=location)
        if record is None:
            return None, plan_id, f"no plan with id {plan_id}"
        plan_dict = record.get("plan")
        if not isinstance(plan_dict, dict):
            return None, plan_id, f"plan record {plan_id} is malformed"
        return plan_from_record(plan_dict), plan_id, ""

    if not uid:
        return None, "", "either --uid or --plan is required"

    match: dict[str, Any] | None = None
    match_id = ""
    for record in read_page_recompile_ledger(store, ledger_path=ledger_path, location=location):
        if record.get("kind") != "plan":
            continue
        plan_dict = record.get("plan")
        if not isinstance(plan_dict, dict) or plan_dict.get("uid") != uid:
            continue
        if not plan_dict.get("valid"):
            continue
        match = plan_dict
        match_id = str(record.get("id") or "")
    if match is None:
        return None, "", f"no valid plan recorded for uid {uid}"
    return plan_from_record(match), match_id, ""


@dataclass
class ApplyOutcome:
    """What :func:`write_apply` produced, for the CLI to report."""

    ok: bool
    reason: str
    issues: tuple[PlanIssue, ...] = ()
    plan_id: str = ""
    uid: str = ""
    created_uids: tuple[str, ...] = ()
    snapshot_sha: str | None = None
    ledger_record_id: str = ""
    post_write_issues: tuple[PlanIssue, ...] = field(default_factory=tuple)


def _undo_id_field(undo_ids: "Mapping[str, str] | None", uid: str) -> dict[str, str]:
    """``{"undo_id": id}`` for a page whose pre-image has an undo entry, else ``{}``."""
    found = (undo_ids or {}).get(uid)
    return {"undo_id": found} if found else {}


def _build_ledger_record(
    *,
    plan_id: str,
    uid: str,
    computed: ComputedApply,
    pre_parent_hash: str,
    post_parent_hash: str,
    target_post_hashes: "Mapping[str, str] | None" = None,
    standalone_post_hashes: "Mapping[str, str] | None" = None,
    sub_page_post_hashes: "Mapping[str, str] | None" = None,
    attach_pages: "Sequence[Mapping[str, Any]]" = (),
    attachments: "Sequence[Attachment] | None" = None,
    pre_image_undo_ids: "Mapping[str, str] | None" = None,
) -> dict[str, Any]:
    """The AC9 record: pre/post content hash and the pre-image git blob id
    for every touched page, the created uids, which units landed where, and
    the merged groups' original unit ids/hashes.

    Issue athenaeum#2548 AC10 widens "every touched page" to the move
    targets, the created standalone pages, and the two pages an ``attach``
    writes -- each with the same four fields, so
    :mod:`athenaeum.page_recompile_undo` needs no new reader to reverse
    them. *target_post_hashes* and *attach_pages* are measured AFTER the
    write (and, for the attach pair, after
    :func:`athenaeum.page_relations.set_relation`), because that is the only
    moment they are true.

    *standalone_post_hashes* (issue athenaeum#2589, Seer finding on PR
    athenaeum#2640) is the same idea applied to a standalone page: falling
    back to ``standalone.text`` (the in-memory, PRE-attach render) when a
    uid is absent from the map keeps every caller that does not pass one
    working exactly as before this fix, but every standalone page a shared
    group mints IS attach-touched (it is the parent side of a
    ``via="fold"`` relation), and ``write_apply`` always supplies the
    measured-after-the-fact value for it.

    *pre_image_undo_ids* (athenaeum#3618) maps a page uid to the id of the undo-area entry
    holding that page's pre-image; each row of a page that has one carries it as
    ``undo_id``, which is what ``athenaeum recompile undo`` restores from within the
    window. A created page has no pre-image and no id.

    *sub_page_post_hashes* (athenaeum#3225) is the same for a sub-page: its hash is
    measured from the re-read bytes, because a screened write may store a version
    that differs from ``sp.text``.
    """
    pages: list[dict[str, Any]] = [
        {
            "uid": uid,
            "path": str(computed.parent_path),
            "pre_content_hash": pre_parent_hash,
            "post_content_hash": post_parent_hash,
            "pre_blob_id": _git_blob_id(computed.parent_pre_text.encode("utf-8")),
            "units": list(computed.parent_unit_ids),
            **_undo_id_field(pre_image_undo_ids, uid),
        }
    ]
    for sp in computed.sub_pages:
        measured_sub_hash = (sub_page_post_hashes or {}).get(sp.uid)
        pages.append(
            {
                "uid": sp.uid,
                "path": str(sp.path),
                "pre_content_hash": "",
                "post_content_hash": (
                    measured_sub_hash
                    if measured_sub_hash is not None
                    else page_content_hash(parse_frontmatter(sp.text)[1])
                ),
                "pre_blob_id": "",
                "units": list(sp.unit_ids),
            }
        )
    for standalone in computed.standalone_pages:
        measured_post_hash = (standalone_post_hashes or {}).get(standalone.uid)
        pages.append(
            {
                "uid": standalone.uid,
                "path": str(standalone.path),
                "pre_content_hash": "",
                "post_content_hash": (
                    measured_post_hash
                    if measured_post_hash is not None
                    else page_content_hash(parse_frontmatter(standalone.text)[1])
                ),
                "pre_blob_id": "",
                "units": list(standalone.unit_ids),
            }
        )
    for target in computed.targets:
        pages.append(
            {
                "uid": target.uid,
                "path": str(target.path),
                "pre_content_hash": target.pre_content_hash,
                "post_content_hash": (target_post_hashes or {}).get(target.uid, ""),
                "pre_blob_id": _git_blob_id(target.pre_text.encode("utf-8")),
                "units": list(target.unit_ids),
                **_undo_id_field(pre_image_undo_ids, target.uid),
            }
        )
    recorded_uids = {str(row.get("uid") or "") for row in pages}
    for row in attach_pages:
        if str(row.get("uid") or "") in recorded_uids:
            continue
        pages.append(dict(row))
    return {
        "v": PAGE_RECOMPILE_LEDGER_VERSION,
        "kind": APPLY_KIND,
        "id": plan_id,
        "ts": now_iso(),
        "uid": uid,
        "unlisted_uids": list(computed.unlisted_uids),
        "created_uids": [sp.uid for sp in computed.sub_pages]
        + [sp.uid for sp in computed.standalone_pages],
        "pages": pages,
        "merges": [
            {
                "group": m.group,
                "destination_uid": m.destination_uid,
                "unit_ids": list(m.unit_ids),
                "unit_hashes": list(m.unit_hashes),
            }
            for m in computed.merges
        ],
        # Issue athenaeum#2548 AC11: what an undo has to reverse that a
        # pre-image restore alone does not NAME -- the relations an attach
        # set (undone by a detach) and the aliases a plan moved.
        "moves": [
            {"uid": t.uid, "units": list(t.unit_ids)} for t in computed.targets if t.unit_ids
        ],
        "attachments": [
            {"child": a.child_uid, "parent": a.parent_uid, "via": a.via, "action": a.action}
            for a in (computed.attachments if attachments is None else attachments)
        ],
        "alias_moves": [{"alias": a.alias, "target": a.target_uid} for a in computed.alias_moves],
    }


#: The two verdicts that authorise a write (issue athenaeum#2548 AC8),
#: read off :mod:`athenaeum.page_recompile_queue`'s own vocabulary rather
#: than restated as literals here -- the queue module owns the verdict
#: words, and three string literals agreeing by eye is how they drift.
APPROVING_VERDICTS: frozenset[str] = frozenset({VERDICT_APPROVE, VERDICT_APPROVE_STRUCTURE_ONLY})


def _cross_page_approval_refusal(
    store: StorageFacade,
    *,
    plan_id: str,
    verdict: str,
    ledger_path: Path | None,
    location: str | None = None,
) -> str:
    """Why a CROSS-PAGE plan may not be applied, or ``""`` (issue
    athenaeum#2548 AC8: "never applied without an approved decision item,
    in every mode").

    Two independent halves, because either alone is forgeable:

    * the caller must present an approving *verdict*. Only
      :func:`athenaeum.decision_answers._apply_page_recompile_answer` has
      one, which is what keeps ``athenaeum recompile apply`` -- an operator
      naming a uid directly -- from applying a cross-page plan behind the
      decision queue's back.
    * the ledger must hold a :data:`~athenaeum.page_recompile_queue.QUEUE_KIND`
      record for this plan id, so the plan really was RAISED as an item.
      Without this a caller passing ``verdict="approve"`` could apply a
      plan nobody was ever asked about.

    **The run MODE is deliberately not consulted.** ``mode`` decides
    whether the nightly phase drafts and raises a plan at all; it has no
    say over whether an answered plan may be written. Reading it here would
    make the refusal mode-dependent, and AC8 requires it to hold in every
    mode -- ``auto`` included.
    """
    if verdict.strip().lower() not in APPROVING_VERDICTS:
        return (
            "cross-page plan: refused, because a plan that moves units to "
            "another page, creates a standalone page, attaches a page or "
            "moves an alias is only ever applied through an approved "
            f"page-recompile decision item (verdict given: {verdict!r})"
        )
    for record in read_page_recompile_ledger(store, ledger_path=ledger_path, location=location):
        if record.get("kind") == QUEUE_KIND and str(record.get("id") or "") == plan_id:
            return ""
    return (
        "cross-page plan: refused, because no page-recompile decision item "
        f"was ever raised for plan {plan_id}"
    )


def _archive_oversize_notices_for_applied_plan(
    store: StorageFacade,
    *,
    name: str,
    plan_id: str,
    location: str | None = None,
) -> int:
    """Archive any open oversize-family notice for *name* once a recompile
    plan has applied to its page (issue athenaeum#2550 AC6).

    An unanswered :data:`~athenaeum.tiers.OVERSIZE_ESCALATION_CONFLICT_TYPES`
    block (``oversize_page``, ``oversize_split`` or ``oversize_log_demote``)
    is a record that a page needed restructuring; a plan just landing on
    that same page is exactly the restructuring it was asking for, so the
    notice is stale. Archived through
    :func:`athenaeum.tiers.archive_pending_blocks` with a reason naming
    *plan_id*, never silently deleted.

    Matched by the page's ``name:`` (the same free-text key
    :func:`~athenaeum.tiers.tier4_escalate`'s own oversize-family dedup
    already keys on -- there is no uid field on a ``PendingQuestion``).

    A notice still carrying a parked observation
    (``pq.recovered_observation``) is left OPEN, same carve-out
    :func:`~athenaeum.tiers.close_moot_notices` already applies: the
    observation it is protecting was never merged anywhere, so closing the
    notice would be the only place that text was held.

    Returns the number of blocks archived (``0`` when there is no pending
    file, no *name*, or no matching unanswered notice without a parked
    observation).
    """
    wiki_path = store.directory("wiki", location=location)
    if not name:
        return 0
    pending_path = wiki_path / "_pending_questions.md"
    if dir_view(wiki_path).files.meta("_pending_questions.md") is None:
        return 0
    from athenaeum.answers import parse_pending_questions
    from athenaeum.tiers import OVERSIZE_ESCALATION_CONFLICT_TYPES, archive_pending_blocks

    questions = parse_pending_questions(pending_path)
    to_archive = {
        pq.raw_block
        for pq in questions
        if not pq.answered
        and pq.conflict_type in OVERSIZE_ESCALATION_CONFLICT_TYPES
        and pq.entity == name
        and not pq.recovered_observation
    }
    if not to_archive:
        return 0
    return archive_pending_blocks(
        pending_path,
        questions,
        to_archive,
        reason=f"page recompile plan {plan_id} applied to this page (issue athenaeum#2550)",
    )


# One undo copy per object this operation replaces: the explicit copy filed below is
# the operation's copy, so the storage layer does not file a second (athenaeum#3790).
@undo_operation()
def write_apply(
    store: StorageFacade,
    *,
    uid: str = "",
    plan_id: str = "",
    client: Any = None,
    config: dict[str, Any] | None = None,
    ledger_path: Path | None = None,
    now: date | None = None,
    verdict: str = "",
    cache_dir: Path | str | None = None,
    location: str | None = None,
) -> ApplyOutcome:
    """Apply ONE recompile plan end to end (issues athenaeum#2540, athenaeum#2548).

    Rolls back a stale journal first (AC10), resolves and re-validates the
    plan (AC1, :func:`compute_apply`), writes every NEW page, then every
    existing move target, then the parent LAST under journal protection,
    sets any attach relation, re-verifies the written pages, appends the
    AC9 ledger record, and makes one snapshot commit
    (:meth:`athenaeum.storage.filestore.FilesystemStore.snapshot`).

    *verdict* is the operator's answer, supplied by
    :func:`athenaeum.decision_answers._apply_page_recompile_answer` (issue
    athenaeum#2548). A **structure-only** plan ignores it: it needs no
    approval beyond the existing run lock, exactly as before. A
    **cross-page** plan is refused outright unless *verdict* is an
    approving one AND this plan was genuinely raised as a
    ``page-recompile`` decision item -- see
    :func:`_cross_page_approval_refusal` for why both halves are checked
    here rather than trusted from the caller.

    ``approve-structure-only`` then applies only the structure-only PART of
    such a plan (AC9). That is DERIVED from *verdict* here rather than
    taken as a second parameter on purpose: two arguments that have to
    agree are two arguments that can disagree, and the failure mode of
    disagreeing is applying a cross-page action under a verdict that
    authorised only the in-page restructure.

    **Concurrent change.** The parent and every existing move target are written with
    ``expect=<version read before the content>``. A page that changed between that read
    and the write rolls the attempt back and the plan is re-read, re-checked against
    its pinned content hash (a changed parent is then ``stale``) and re-computed, at
    most :data:`_MAX_APPLY_ATTEMPTS` times. Then the result is ``ok=False`` with a
    ``conflict`` reason and nothing written: this function never raises
    :class:`~athenaeum.storage.ConflictError`.
    """
    # The knowledge root is the default wiki's parent whichever wiki is meant (athenaeum#3919).
    knowledge_root = store.directory("wiki").parent
    reader_config = config  # a local, so `config` is not itself handed to the seam call
    rollback_stale_journal(store, location=location)

    plan, resolved_plan_id, error = _load_plan_for_apply(
        store, uid=uid, plan_id=plan_id, ledger_path=ledger_path, location=location
    )
    if plan is None:
        return ApplyOutcome(ok=False, reason=error, plan_id=resolved_plan_id, uid=uid)

    if plan.scope != SCOPE_STRUCTURE_ONLY:
        refusal = _cross_page_approval_refusal(
            store,
            plan_id=resolved_plan_id,
            verdict=verdict,
            ledger_path=ledger_path,
            location=location,
        )
        if refusal:
            return ApplyOutcome(
                ok=False,
                reason=refusal,
                plan_id=resolved_plan_id,
                uid=plan.uid,
            )

    for attempt in range(_MAX_APPLY_ATTEMPTS):
        index = load_entity_index(
            store,
            resolve_locator_surfaces(knowledge_root, config),
            reader=content_reader_for(knowledge_root, reader_config),
            location=location,
        )
        page_path = index.get_by_uid(plan.uid)
        if page_path is None:
            return ApplyOutcome(
                ok=False,
                reason=f"no page with uid {plan.uid}",
                plan_id=resolved_plan_id,
                uid=plan.uid,
            )
        try:
            # The version is read before the bytes: the parent is written with it below.
            text, parent_version = _read_page_versioned(page_path)
        except AccessDenied:
            raise
        except OSError as exc:
            return ApplyOutcome(
                ok=False, reason=f"unreadable page: {exc}", plan_id=resolved_plan_id, uid=plan.uid
            )
        page_meta, page_body = parse_frontmatter(text)
        if not isinstance(page_meta, dict):
            return ApplyOutcome(
                ok=False,
                reason="page frontmatter did not parse to a mapping",
                plan_id=resolved_plan_id,
                uid=plan.uid,
            )

        # AC1: a plan whose pinned content hash no longer matches is stale.
        if page_content_hash(page_body) != plan.content_hash:
            return ApplyOutcome(
                ok=False,
                reason="stale: the page's content has changed since this plan was made",
                plan_id=resolved_plan_id,
                uid=plan.uid,
            )

        segment = segment_page(page_body)
        today = (now or date.today()).isoformat()
        usage = TokenUsage()
        computed = compute_apply(
            plan=plan,
            segment=segment,
            page_meta=page_meta,
            page_body=page_body,
            page_text=text,
            page_path=page_path,
            store=store,
            location=location,
            today=today,
            config=config,
            client=client,
            usage=usage,
            index=index,
            plan_id=resolved_plan_id,
            structure_only=verdict.strip().lower() == VERDICT_APPROVE_STRUCTURE_ONLY,
        )
        if not computed.ok:
            return ApplyOutcome(
                ok=False,
                reason="plan rejected at apply time",
                issues=computed.issues,
                plan_id=resolved_plan_id,
                uid=plan.uid,
            )

        assert computed.parent_path is not None  # ok implies this is set

        # The Plan's write order, in one place: NEW pages first (sub-pages then
        # standalone pages -- a pure addition either way), then every existing
        # move target, then the parent LAST.
        # athenaeum#2621: refuse the whole apply, before anything is written, if any
        # page it would write (or rewrite) lives on a read-only surface.
        for _path in (
            [sp.path for sp in computed.sub_pages]
            + [sp.path for sp in computed.standalone_pages]
            + [t.path for t in computed.targets]
            + [computed.parent_path]
        ):
            _ro_refusal = refuse_read_only_write(_path, knowledge_root, config, op="page recompile")
            if _ro_refusal is not None:
                return ApplyOutcome(
                    ok=False,
                    reason=f"{_ro_refusal}; nothing was written",
                    plan_id=resolved_plan_id,
                    uid=plan.uid,
                )

        # A sub-page is about its parent's subject, so the parent's cleared values stay
        # cleared there. A standalone page or another existing page is not. Before the
        # check below, which asks what is cleared.
        for sp in computed.sub_pages:
            carry_clears(store, [clear_page_ref(plan.uid)], sp.uid, location=location)

        # athenaeum#2619: refuse the whole apply, before anything is written, if any
        # page it would write links to a page on a more private store, or has a value
        # nobody cleared (athenaeum#4002).
        for _path, _text in (
            [(sp.path, sp.text) for sp in computed.sub_pages]
            + [(sp.path, sp.text) for sp in computed.standalone_pages]
            + [(t.path, t.text) for t in computed.targets]
            + [(computed.parent_path, computed.parent_text)]
        ):
            if not admit_page_write(
                store,
                _path,
                _text,
                index=index,
                config=config,
                source="page-recompile",
                location=location,
                text_from=[text],
            ):
                return ApplyOutcome(
                    ok=False,
                    reason=(
                        "store-boundary: a page of this plan would link to a page on a more "
                        "private store or has a value nobody cleared (the log says which); "
                        "nothing was written"
                    ),
                    plan_id=resolved_plan_id,
                    uid=plan.uid,
                )

        # athenaeum#3618: every page this apply REPLACES (each existing move target and the
        # parent) has its pre-image copied into the shared undo area first, on every storage
        # medium, and the apply records the entry ids. A copy that cannot be written
        # refuses the whole apply before anything is written.
        pre_image_undo_ids: dict[str, str] = {}
        try:
            for _uid, _path in [(t.uid, t.path) for t in computed.targets] + [
                (plan.uid, computed.parent_path)
            ]:
                pre_image_undo_ids[_uid] = _undo_copy(store, _path, cache_dir)
        except Exception as exc:  # noqa: BLE001 — any failure to copy must keep every page
            return ApplyOutcome(
                ok=False,
                reason=(
                    f"undo copy could not be written ({type(exc).__name__}): {exc}; "
                    "nothing was written"
                ),
                plan_id=resolved_plan_id,
                uid=plan.uid,
            )

        new_paths = [sp.path for sp in computed.sub_pages] + [
            sp.path for sp in computed.standalone_pages
        ]
        _write_journal(
            store,
            plan_id=resolved_plan_id,
            uid=plan.uid,
            parent_path=computed.parent_path,
            pre_content_hash=plan.content_hash,
            new_paths=new_paths,
            location=location,
        )

        # (path, version of what this apply wrote there): the rollback below removes or
        # restores a page only while it is still that version.
        written: list[tuple[Path, str]] = []
        restored: list[tuple[TargetPageEdit, str]] = []
        try:
            # New pages are created (``expect=None``); every existing page is replaced
            # only at the version it was read at, so a change since that read is a
            # ``ConflictError`` here, never a silently lost update.
            for sp in computed.sub_pages:
                written.append((sp.path, _put_page(sp.path, sp.text, expect=None)))
                note_vault_page(vault_for_path(sp.path, config, knowledge_root))
            for standalone in computed.standalone_pages:
                written.append(
                    (standalone.path, _put_page(standalone.path, standalone.text, expect=None))
                )
                note_vault_page(vault_for_path(standalone.path, config, knowledge_root))
            for target in computed.targets:
                restored.append(
                    (target, _put_page(target.path, target.text, expect=target.version))
                )
            _put_page(computed.parent_path, computed.parent_text, expect=parent_version)
        except ConflictError:
            # A page changed after this attempt read it. Undo what it wrote and re-plan
            # against the fresh content (the loop re-reads, re-checks the pinned content
            # hash and re-computes), up to the bound.
            _rollback_apply(written, restored)
            _remove_journal(store, location=location)
            if attempt + 1 < _MAX_APPLY_ATTEMPTS:
                continue
            return ApplyOutcome(
                ok=False,
                reason=(
                    f"{REASON_CONFLICT}: the page set kept changing during "
                    f"{_MAX_APPLY_ATTEMPTS} attempts; nothing was written"
                ),
                plan_id=resolved_plan_id,
                uid=plan.uid,
            )
        except Exception:
            # An existing target is NOT a pure addition, so unlinking is not the
            # reversal: its own pre-image is already in hand
            # (:attr:`TargetPageEdit.pre_text`), which is what makes a failure
            # part-way through the target run recoverable in process rather than
            # only through the journal.
            _rollback_apply(written, restored)
            _remove_journal(store, location=location)
            raise
        break

    for sp in computed.sub_pages:
        carry_put_back(store, [clear_page_ref(plan.uid)], sp.uid, sp.text)

    # athenaeum#3225: a screened write may store a version other than the text given
    # (a private value replaced by a vault pointer). The post-write checks compare the
    # final re-read against the STORED version, captured here before `set_relation`
    # touches anything, so screening alone never reads as a write-path defect.
    stored_text: dict[Path, str] = {
        p: _reread_page(p)
        for p in (
            [sp.path for sp in computed.sub_pages]
            + [sp.path for sp in computed.standalone_pages]
            + [t.path for t in computed.targets]
            + ([computed.parent_path] if computed.parent_path is not None else [])
        )
    }

    def _unit_expected(path: Path, given: str, unit_text: str) -> bool:
        """Whether *unit_text* must survive in the re-read page.

        Unscreened (stored == given) it always must; for a screened page it must only
        when the stored version still carries it.
        """
        stored = stored_text[path]
        return stored == given or unit_text in parse_frontmatter(stored)[1]

    # AC6: the relation is set through page_relations.py's own writer, with
    # `via="attach"`, AFTER the parent has its final body -- `set_relation`
    # re-reads both pages from disk and edits only the breadcrumb and the
    # Sub-pages block, so composing it on top of the final body is what
    # keeps the attach from changing any other body text. Every refusal it
    # can make was already pre-checked by `_attachment_issues`; a residual
    # one is reported as a post-write issue rather than silently dropped.
    #
    # **A refused attach still leaves `ok=True`, deliberately** (Seer
    # finding on PR athenaeum#2579, considered and kept). By the time this
    # loop runs every page has been written and the writes are correct;
    # `post_write_issues` is this module's established channel for "the
    # write happened, and here is what is off about it" -- the equally
    # serious `post-write-byte-mismatch` and `post-write-dangling-marker`
    # cases already report that way. Flipping `ok` to False here would be
    # actively worse: `decision_answers` closes the queue item only on
    # success, so the item would stay open over a page that HAS been
    # rewritten, and the next answer would be refused by the content-hash
    # pin -- an item nobody can ever discharge. The honest reporting fix is
    # the ledger one below (only landed attachments are recorded), so an
    # undo never chases a relation that was never set.
    attach_issues: list[PlanIssue] = []
    attach_pages: list[dict[str, Any]] = []
    attached: list[Attachment] = []
    for attachment in computed.attachments:
        pair_pre: dict[str, tuple[Path, str]] = {}
        pair_undo: dict[str, str] = {}
        for pair_uid in (attachment.child_uid, attachment.parent_uid):
            pair_path = index.get_by_uid(pair_uid)
            if pair_path is not None:
                pair_pre[pair_uid] = (pair_path, _reread_page(pair_path))
        # athenaeum#3618: the relation rewrites both pages, so each has an undo copy
        # first; one that cannot be written leaves the pair as it is, reported like any
        # other refused attach.
        try:
            for pair_uid, (pair_path, _pre) in pair_pre.items():
                pair_undo[pair_uid] = _undo_copy(store, pair_path, cache_dir)
        except Exception as exc:  # noqa: BLE001 — any failure to copy must keep the pages
            attach_issues.append(
                PlanIssue(
                    "attach-refused",
                    f"{attachment.child_uid} under {attachment.parent_uid}: undo copy "
                    f"could not be written ({type(exc).__name__}): {exc}",
                )
            )
            continue
        try:
            set_relation(
                store,
                child_uid=attachment.child_uid,
                parent_uid=attachment.parent_uid,
                via=attachment.via,
                config=config,
                location=location,
            )
        except (RelationError, ValueError, ConflictError) as exc:
            # ConflictError: the relation writer's own bounded retry gave up on a page
            # that kept changing. Like a refusal it leaves the pages this apply wrote in
            # place, so it is reported as an attach issue, never raised past the ledger.
            attach_issues.append(
                PlanIssue(
                    "attach-refused",
                    f"{attachment.child_uid} under {attachment.parent_uid}: {exc}",
                )
            )
            continue
        attached.append(attachment)
        for pair_uid, (pair_path, pre_text) in pair_pre.items():
            _, post_body = parse_frontmatter(_reread_page(pair_path))
            attach_pages.append(
                {
                    "uid": pair_uid,
                    "path": str(pair_path),
                    "pre_content_hash": page_content_hash(parse_frontmatter(pre_text)[1]),
                    "post_content_hash": page_content_hash(post_body),
                    "pre_blob_id": _git_blob_id(pre_text.encode("utf-8")),
                    "units": [],
                    **_undo_id_field(pair_undo, pair_uid),
                }
            )
    _remove_journal(store, location=location)

    # AC5/AC6: re-run the conservation and marker-resolution checks AGAINST
    # THE RE-READ BYTES -- not the in-memory values already trusted above --
    # so a defect in the write path itself (encoding, atomic_write_text) is
    # caught rather than assumed away.
    units_by_id_for_postcheck = {unit.unit_id: unit for unit in segment.units}
    post_issues: list[PlanIssue] = [*computed.notes, *attach_issues]

    # Issue athenaeum#2550 AC6: the plan just applied is exactly what an
    # open oversize-family notice for this page was asking a human to
    # arrange -- archive it now rather than leaving it open over a page
    # that has already been restructured. Covers both this function's
    # callers: the operator-approved ``recompile apply`` CLI path AND the
    # athenaeum#2549 nightly auto-apply path, since both land here.
    #
    # Issue athenaeum#2581 (Seer finding on PR athenaeum#2581, review of
    # athenaeum#2550): this runs AFTER every page is written and the
    # journal is already removed, so a failure here (a parse error in
    # ``_pending_questions.md``, an ``OSError`` mid-rewrite) must NEVER
    # propagate out of this function -- doing so would skip the ledger
    # record and the snapshot commit below, leaving the wiki in exactly
    # the state athenaeum#2548's own undo reasoning calls worse than
    # refusing up front: already restructured, with no durable record
    # that it happened. Archiving a stale notice is best-effort cleanup,
    # not part of the apply's own correctness -- caught broadly (an
    # ``OSError`` from the rewrite and a parse-shape error from a
    # corrupt pending file are both plausible and both equally NOT a
    # reason to lose the apply's own record) and reported the same way
    # every other "the write happened, and here is what is off about
    # it" case already is: appended to ``post_issues``, never raised,
    # ``ok`` left ``True``.
    try:
        _archive_oversize_notices_for_applied_plan(
            store,
            name=str(page_meta.get("name") or ""),
            plan_id=resolved_plan_id,
            location=location,
        )
    except Exception as exc:  # noqa: BLE001 -- best-effort cleanup, see comment above
        log.warning(
            "page-recompile apply %s: archiving the oversize-family notice for "
            "%s failed (issue athenaeum#2550/#2581) -- the plan itself still "
            "applied successfully: %s",
            resolved_plan_id,
            plan.uid,
            exc,
        )
        post_issues.append(PlanIssue("post-write-oversize-notice-archive-failed", plan.uid))
    assert computed.parent_path is not None  # ok implies this is set
    reread_parent = _reread_page(computed.parent_path)
    _, reread_parent_body = parse_frontmatter(reread_parent)
    if not computed.attachments and reread_parent != stored_text[computed.parent_path]:
        # Skipped when an attach ran: `set_relation` legitimately rewrote
        # the parent's breadcrumb or Sub-pages block on top of the body this
        # function wrote, so a byte comparison against the pre-attach text
        # would report every successful attach as a write-path defect. The
        # unit-presence and marker-resolution checks below still run, and
        # they are the ones that would catch content loss.
        post_issues.append(PlanIssue("post-write-byte-mismatch", plan.uid))
    for unit_id in computed.parent_unit_ids:
        if (
            _unit_expected(
                computed.parent_path,
                computed.parent_text,
                units_by_id_for_postcheck[unit_id].text,
            )
            and units_by_id_for_postcheck[unit_id].text not in reread_parent_body
        ):
            post_issues.append(PlanIssue("post-write-unit-missing", unit_id))
    marker_check_parent = check_marker_resolution(reread_parent_body)
    if not marker_check_parent.ok:
        post_issues.append(PlanIssue("post-write-dangling-marker", plan.uid))

    sub_page_post_hashes: dict[str, str] = {}
    for sp in computed.sub_pages:
        reread_text = _reread_page(sp.path)
        _, reread_body = parse_frontmatter(reread_text)
        sub_page_post_hashes[sp.uid] = page_content_hash(reread_body)
        if reread_text != stored_text[sp.path]:
            post_issues.append(PlanIssue("post-write-byte-mismatch", sp.uid))
        for unit_id in sp.child_unit_ids:
            unit_text = renormalise_heading(units_by_id_for_postcheck[unit_id].text)
            if _unit_expected(sp.path, sp.text, unit_text) and unit_text not in reread_body:
                post_issues.append(PlanIssue("post-write-unit-missing", unit_id))
        marker_check = check_marker_resolution(reread_body)
        if not marker_check.ok:
            post_issues.append(PlanIssue("post-write-dangling-marker", sp.uid))

    # Issue athenaeum#2548: the same three post-write checks over every
    # standalone page and every move target, against the RE-READ bytes.
    #
    # Issue athenaeum#2589: a shared-content page (minted as one of THIS
    # module's own `standalone_pages` entries) is the PARENT side of a
    # `via="fold"` relation set below, in the SAME apply -- `set_relation`
    # legitimately rewrites its Sub-pages block on top of the bytes this
    # function wrote, mirroring the parent page's own `not
    # computed.attachments` exemption above (around `reread_parent`). The
    # unit-presence and marker-resolution checks below still run
    # unconditionally -- they are the ones that would catch content loss.
    shared_page_uids = {a.parent_uid for a in computed.attachments if a.via == "fold"}
    # Issue athenaeum#2589 (Seer finding on PR athenaeum#2640): a shared
    # page's RE-READ bytes, after `set_relation` below has had its chance
    # to append the Sub-pages block, are what the ledger must record as
    # `post_content_hash` too -- not `standalone.text`, the in-memory,
    # pre-attach render. Recording the latter made `page_recompile_undo`
    # compare a shared page's CURRENT (post-attach) hash against a hash
    # that was always going to differ, so a direct undo queued itself as
    # "changed since apply" on a page nothing external ever touched. Built
    # here, uniformly, for every standalone page (not only shared ones):
    # for one that was never attach-touched this is simply the same value
    # `standalone.text` already carries, so there is nothing to choose
    # between -- the SAME "measure after set_relation, not before" rule
    # `target_post_hashes` below already applies to move targets.
    standalone_post_hashes: dict[str, str] = {}
    for standalone in computed.standalone_pages:
        reread_text = _reread_page(standalone.path)
        _, reread_body = parse_frontmatter(reread_text)
        standalone_post_hashes[standalone.uid] = page_content_hash(reread_body)
        if reread_text != stored_text[standalone.path] and standalone.uid not in shared_page_uids:
            post_issues.append(PlanIssue("post-write-byte-mismatch", standalone.uid))
        for section in standalone.inserted_texts:
            if (
                _unit_expected(standalone.path, standalone.text, section)
                and section not in reread_body
            ):
                post_issues.append(PlanIssue("post-write-unit-missing", standalone.uid))
        if not check_marker_resolution(reread_body).ok:
            post_issues.append(PlanIssue("post-write-dangling-marker", standalone.uid))

    target_post_hashes: dict[str, str] = {}
    attach_touched = {a.child_uid for a in computed.attachments} | {
        a.parent_uid for a in computed.attachments
    }
    for target in computed.targets:
        reread_text = _reread_page(target.path)
        _, reread_body = parse_frontmatter(reread_text)
        target_post_hashes[target.uid] = page_content_hash(reread_body)
        if target.uid not in attach_touched and reread_text != stored_text[target.path]:
            post_issues.append(PlanIssue("post-write-byte-mismatch", target.uid))
        for section in target.inserted_texts:
            if _unit_expected(target.path, target.text, section) and section not in reread_body:
                post_issues.append(PlanIssue("post-write-unit-missing", target.uid))
        if not check_marker_resolution(reread_body).ok:
            post_issues.append(PlanIssue("post-write-dangling-marker", target.uid))

    pre_parent_hash = plan.content_hash
    post_parent_hash = page_content_hash(reread_parent_body)
    ledger_record = _build_ledger_record(
        plan_id=resolved_plan_id,
        uid=plan.uid,
        computed=computed,
        pre_parent_hash=pre_parent_hash,
        post_parent_hash=post_parent_hash,
        target_post_hashes=target_post_hashes,
        standalone_post_hashes=standalone_post_hashes,
        sub_page_post_hashes=sub_page_post_hashes,
        attach_pages=attach_pages,
        # Only the attachments that actually LANDED (Seer finding on PR
        # athenaeum#2579). The ledger is what `page_recompile_undo` detaches
        # from, so recording a refused attach would send an undo chasing a
        # relation that was never set -- harmless today (the detach tolerates
        # it) but a false audit record either way, and the ledger's whole job
        # is to say what happened.
        attachments=tuple(attached),
        pre_image_undo_ids=pre_image_undo_ids,
    )
    target_ledger = (
        ledger_path
        if ledger_path is not None
        else default_page_recompile_ledger_path(store, location=location)
    )
    _append_record(target_ledger, ledger_record)

    snapshot_sha = open_history_store(config, knowledge_root).snapshot(
        f"page-recompile apply {plan.uid} ({resolved_plan_id})"
    )

    return ApplyOutcome(
        ok=True,
        reason="applied",
        plan_id=resolved_plan_id,
        uid=plan.uid,
        created_uids=tuple(sp.uid for sp in computed.sub_pages)
        + tuple(sp.uid for sp in computed.standalone_pages),
        snapshot_sha=snapshot_sha,
        ledger_record_id=resolved_plan_id,
        post_write_issues=tuple(post_issues),
    )


__all__ = [
    "APPLY_KIND",
    "find_never_merge_rulings",
    "APPROVING_VERDICTS",
    "JOURNAL_FILENAME",
    "REASON_CONFLICT",
    "AliasMove",
    "ApplyOutcome",
    "Attachment",
    "ComputedApply",
    "MergeAccounting",
    "NewStandalonePage",
    "NewSubPage",
    "TargetPageEdit",
    "access_widening_reason",
    "compute_apply",
    "relocation_note",
    "renormalise_heading",
    "rollback_stale_journal",
    "write_apply",
]
