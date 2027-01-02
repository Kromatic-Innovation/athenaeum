# SPDX-License-Identifier: Apache-2.0
"""Compile one raw file: classify it, derive the page actions, write the pages.

:func:`process_one` runs one raw file through every tier. :func:`_apply_tier3_results`
writes what tier 3 derived for it, whether the file finished or ran over its budget
part-way. The run loop in :mod:`athenaeum.librarian` calls :func:`process_one` and is
never imported here (athenaeum#3349).

Layering: tier 6 routine.
"""

from __future__ import annotations

import functools
import inspect
import logging
from collections.abc import Collection, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Concatenate, ParamSpec, TypeVar, cast

from athenaeum import pii_attribution
from athenaeum import storage as _storage
from athenaeum.adapter_provenance import SOURCE_OBJECT_ID_KEYS, record_adapter_provenance_for_pages
from athenaeum.authority import AuthorityManifest
from athenaeum.clock import log_slow_step, phase_clock
from athenaeum.compile_io import path_exists, read_text, require_given, write_page_text
from athenaeum.compile_routing import (
    PERSON_ENTITY_TYPE,
    classify_route,
    correspondent_from_raw,
    resolved_correspondent_uid,
    route_question,
)
from athenaeum.config_core import resolve_cache_dir
from athenaeum.field_constraints import guard_entity_field_constraints
from athenaeum.intake import is_structured_jsonl_raw_file, tier0_passthrough
from athenaeum.intake_destination import (
    belongs_in_a_private_place,
    destination_for_new_entity,
    store_away_for,
    vault_page_exists,
    without_public_companies,
)
from athenaeum.models import (
    EntityAction,
    EntityIndex,
    EscalationItem,
    ProcessingResult,
    RawFile,
    RawFileOverBudgetError,
    TokenUsage,
    WikiEntity,
    do_not_log,
    parse_frontmatter,
    shown_name,
)
from athenaeum.name_structure import collect_create_name_variant_candidates
from athenaeum.never_ingest import NEVER_INGEST_TIER_ENTITY, check_and_refuse
from athenaeum.note_progress import ALREADY_WRITTEN, progress_of
from athenaeum.note_rights import rights_of
from athenaeum.owner_memory_bridge import is_owner_only_raw, restrict_to_owner
from athenaeum.page_names import page_uid
from athenaeum.person_hints import build_hint_action, build_person_hints, cap_hint_claims
from athenaeum.person_registry import PersonRegistry
from athenaeum.pii import ExcludedRecordIndex
from athenaeum.provider import LLMBackend
from athenaeum.questions_aside import about_pages_to_come, for_the_public_queue
from athenaeum.queue_privacy import answered_page
from athenaeum.registry import assert_handles_placed, collect_handles
from athenaeum.relatedness import run_index as relatedness_run_index
from athenaeum.relatedness import stamp_related_edges
from athenaeum.relevance_classify import (
    CategoryDrop,
    gate_classified_entities,
    gate_update_actions,
)
from athenaeum.relevance_policy import RelevancePolicy, gate_raw_content
from athenaeum.schema_amendment_proposals import record_field_group_misfits
from athenaeum.schemas import validate_wiki_meta
from athenaeum.screening import keep_note_access, note_access
from athenaeum.self_resolving import flag_self_resolving_claims
from athenaeum.storage import (
    MISSING,
    BackendError,
    PrivateStoreAway,
    ReadOnlySurfaceError,
    StorageConfigError,
    compile_wiki,
    content_reader_for,
    discarded_page_types,
    gave_to_private_page,
    hold_counts,
    load_config,
    note_vault_page,
    off_page_fields,
    refuse_read_only_write,
)
from athenaeum.storage_settings import resolve_storage_config_with_adapter
from athenaeum.store_links import admit_page_write
from athenaeum.strict_notes import (
    PAGE_FAILED,
    Hold,
    hold_after_model,
    hold_before_model,
    hold_for_private_page,
    private_pages,
)
from athenaeum.stricter_note import (
    WITHHELD,
    NoteGuard,
    asked_openly,
    guard_for,
    keep_off_pages,
    keep_pointers,
    kept_apart,
    private_ref,
)
from athenaeum.structured_upsert import STATUS_APPLIED as STRUCTURED_UPSERT_APPLIED
from athenaeum.structured_upsert import STATUS_REFUSED as STRUCTURED_UPSERT_REFUSED
from athenaeum.structured_upsert import tier0_structured_upsert
from athenaeum.stuck_ledger import PRIVATE_PAGE_EXISTS, PRIVATE_STORE_AWAY
from athenaeum.tier0_marks import record_correspondent_contact, tier0_marks
from athenaeum.tiers import (
    TIER2_ADDRESS_RESOLVED_MARKER,
    TIER2_ADDRESS_UNRESOLVED_MARKER,
    Tier2ParseStats,
    UnreadableClassificationError,
    access_is_stricter_than_default,
    address_questions,
    attach_contradiction_writeback_copy,
    capped_claim_escalations,
    first_names,
    follow_folds,
    gate_create_name_classifications,
    hint_claim_cap,
    hold_past_cap,
    join_claims,
    late_person_claims,
    left_out_escalations,
    mark_namesakes,
    note_excerpt,
    note_start,
    parked,
    partition_code_artifact_classifications,
    past_cap_updates,
    person_aliases,
    refuse_merge_that_drops_page,
    resolve_address_named_classifications,
    tier1_programmatic_match,
    tier2_classify,
    tier3_derive_actions,
    tier4_escalate,
    unread_passages,
    unwritten_claim_escalation,
    without_addresses,
)
from athenaeum.wiki_write_guard import guard_entity_write_type, resolve_admitted_wiki_types

log = logging.getLogger(__name__)


def _retain_raw_on_read_only(result: ProcessingResult, exc: Exception) -> ProcessingResult:
    """Record a read-only-surface refusal so the raw is KEPT, never consumed (athenaeum#2621).

    The entity loop deletes (or quarantines) a raw whose ``process_one``
    returned without ``retain_raw``; a refusal must not lose the user's input.
    The refusal is counted on ``result.read_only_refused`` and named in
    ``result.skipped``.
    """
    log.warning("  Refused (read-only surface): %s: %s", type(exc).__name__, exc)
    result.read_only_refused += 1
    away = isinstance(exc, PrivateStoreAway)
    result.skipped.append(PRIVATE_STORE_AWAY if away else "read-only-surface")
    result.retain_raw = True
    result.refused_otherwise = True
    return result


def _keep(result: ProcessingResult, raw: RawFile, hold: Hold) -> ProcessingResult:
    """Record that *raw* is kept and that nothing of it is written, not even as a dropped fact."""
    log.warning("  Raw %s is kept: %s", raw.ref, hold.reason)
    result.skipped.append(hold.label)
    result.relevance_drops.clear()
    result.retain_raw = True
    return result


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _under_call_config(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Run *fn* while the knowledge root is also open with the call's own ``config``.

    *fn* writes through the store it is given, and its ``config`` is a second source of
    refusals: a write that either one denies is refused, as for a ``read_only`` surface
    (athenaeum#3919). A write by path asks every store that is open on its location, so
    a ``config`` that differs from the store's is enforced by holding a store opened
    with it for the call.
    """
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        from athenaeum.store_decisions import open_store_scope

        given = signature.bind(*args, **kwargs).arguments
        store: Any = given.get("store")  # compile_wiki refuses anything but a store
        location = given.get("wiki_location")
        root = compile_wiki(store, location)[2]
        config = given.get("config")
        if config is None:
            config = load_config(root)
        if store._refuses_all_that(config):
            return fn(*args, **kwargs)
        held = store._config
        with open_store_scope(root, resolve_storage_config_with_adapter(config, held, location)):
            return fn(*args, **kwargs)

    return wrapper


def _tell_pages_written(
    apply: Callable[Concatenate[ProcessingResult, _P], None],
) -> Callable[Concatenate[ProcessingResult, _P], None]:
    """An ``OSError`` out of *apply* says how many pages were written before it: a retry
    merges the note into those pages a second time."""

    @functools.wraps(apply)
    def told(result: ProcessingResult, /, *args: _P.args, **kwargs: _P.kwargs) -> None:
        try:
            apply(result, *args, **kwargs)
        except OSError as exc:
            exc.athenaeum_pages_written = result.pages_written  # type: ignore[attr-defined]
            raise

    return told


def _retain_on_label_change(result: ProcessingResult, raw: RawFile | None, page: Path) -> None:
    """A label changed while the note was compiled: *page* is not written and the raw file
    waits, so that the next run decides with the labels as they are (athenaeum#4490)."""
    log.warning(
        "  Not written (a label changed during the compile): %s from %s",
        page.name,
        raw.ref if raw else "?",
    )
    result.retain_raw = True


@_under_call_config
@_tell_pages_written
def _apply_tier3_results(
    result: ProcessingResult,
    *,
    new_entities: list[WikiEntity],
    pending_updates: list[tuple[Path, str]],
    updated_uids: list[str],
    escalations: list[EscalationItem],
    store: _storage.StorageFacade,
    wiki_location: str | None = None,
    index: EntityIndex,
    config: dict[str, object] | None,
    incoming_handles: dict[str, object] | None = None,
    raw: RawFile | None = None,
    private_names: Collection[str] = (),
    excluded_index: ExcludedRecordIndex | None = None,
    guard: NoteGuard | None = None,
) -> None:
    """Write a Tier-3 result set to disk and fold it into *result* in place.

    *store* is the open store of the knowledge root and *wiki_location* the location
    of it whose pages are written, ``None`` for the default one (athenaeum#3919). The
    merge and create writes and the field-constraint and type guards' parked copies
    and ledgers are gated and screened by it, and a new page's destination and the
    correspondent's contact record are resolved through it.

    Shared by :func:`process_one`'s clean-completion path and its
    over-budget partial-progress path (issue athenaeum#994) so both apply the
    EXACT same write/validate/register/escalate sequence — the two paths
    must be indistinguishable on disk for the entities that made it in
    either way. Callers pass either a full Tier-3 result (clean completion)
    or the partial payload carried on a caught
    :class:`~athenaeum.models.RawFileOverBudgetError` (bound tripped
    mid-file); this function does not know or care which.

    ``incoming_handles`` (issue athenaeum#1109) is :func:`athenaeum.registry.collect_handles`
    applied to the source raw file's OWN frontmatter, or ``None``/``{}`` when
    it carried none. When non-empty, every key it names must appear on at
    least one of *new_entities* / *pending_updates* — Tier 2/3 has no schema
    awareness of the athenaeum#453 source-handle keys and would otherwise fold them
    into page-body prose, the exact defect athenaeum#1109 exists to close.
    Checked BEFORE any write below, so a miss refuses the whole batch rather
    than partially writing it: :func:`athenaeum.registry.assert_handles_placed`
    raises :class:`~athenaeum.registry.UnplaceableSourceHandleError`, which
    propagates out of this function (and out of :func:`process_one`)
    uncaught — the same "raw stays on disk, run continues, failure is
    ledgered" contract every other Tier-2/3 processing failure already gets
    from the entity-sweep loop's generic exception handler. The over-budget
    partial-progress call site deliberately passes ``None`` here — see its
    call site's comment — to preserve issue athenaeum#994's guarantee that
    already-computed partial progress always lands durably.

    ``raw`` (issue athenaeum#1462, keyword-only, ``None`` default) is the raw
    file this whole result set was derived from. When supplied, this is the
    one place in the pipeline where a raw record's frontmatter and the
    uid(s) it just landed on are both known at once — see
    :mod:`athenaeum.adapter_provenance`'s module docstring for why that
    makes this the compile-time join point the ledger is written from.
    ``None`` (every pre-athenaeum#1462 caller, and any caller with no raw
    file to attribute to) skips the ledger write entirely.

    ``excluded_index`` (issue athenaeum#1948, keyword-only, ``None`` default)
    is the compile run's shared
    :class:`~athenaeum.pii.ExcludedRecordIndex`, threaded in for
    :func:`~athenaeum.tier0_marks.record_correspondent_contact` — the one thing in
    this function that reads or writes the excluded contacts surface. ``None``
    keeps the unindexed per-call behaviour (a fresh surface scan), exactly as
    :func:`~athenaeum.pii.record_observed_contact_value` documents; it never
    disables the recording itself.
    """
    _wres, wiki_root, knowledge_root = compile_wiki(store, wiki_location)
    settings = config or load_config(knowledge_root)
    if guard is not None:  # athenaeum#4490: the label first, then where the page goes
        for _new in new_entities:
            guard.label_new_entity(_new)
    away = store_away_for(new_entities, settings, store)
    if away is not None:
        _retain_raw_on_read_only(result, away)
        return
    # Asked before the next line says so of this run.
    gave = raw is not None and gave_to_private_page(store, raw.ref)
    hold = hold_for_private_page(
        raw, new_entities, asked_openly(guard, escalations), private_names, store, settings,
        location=_wres.location, constraints=True, apart=kept_apart(guard),
    )  # fmt: skip
    if hold is not None and raw is not None:
        _keep(result, raw, hold)
        return
    if incoming_handles:
        _written_metas: list[dict[str, object]] = []
        for _, _pending_content in pending_updates:
            _pending_meta, _ = parse_frontmatter(_pending_content)
            if _pending_meta:
                _written_metas.append(_pending_meta)
        for _entity in new_entities:
            _entity_meta, _ = parse_frontmatter(_entity.render())
            if _entity_meta:
                _written_metas.append(_entity_meta)
        assert_handles_placed(incoming_handles, _written_metas)

    # Issue athenaeum#1416: uids from `updated_uids` whose paired merge write
    # actually landed on disk (i.e. was NOT refused by the field-constraint
    # guard below). `tier3_derive_actions` appends to `pending_updates` and
    # `updated_uids` together, one call site, in lockstep (see that
    # function's `pending_updates.append` / `updated_uids.append` pair), so
    # index i of one is index i of the other for every real caller; every
    # direct test call site passes them pre-paired the same way. Built here
    # instead of just reusing `updated_uids` so a refused merge is excluded
    # from both the adapter-provenance ledger below and `result.updated` —
    # counting an uncommitted write as "updated" would misreport AC7's
    # refuse-and-surface contract as a silent success.
    # Write-boundary field-constraint guard (issue athenaeum#1416): the merge
    # path writes an EXISTING page, so unlike the type guard below there is no
    # "new page" to admit/refuse by type — this is the join point for AC5's
    # counter-example (a Tier-3 merge writing a forbidden field onto an
    # already-existing page). A deployment with no declared
    # wiki/_schema/field-constraints.md pays one fast no-op check and never
    # reaches the parse below (see guard_entity_field_constraints's own fast
    # path). A refused merge leaves the pre-existing page byte-for-byte
    # untouched — the violating content is parked and ledgered, never applied
    # and never counted in result.updated.
    #
    # Evaluated as its own pass, BEFORE the athenaeum#1949 routing verdict
    # below, because that verdict has to know which updates will ACTUALLY be
    # written: an update to the correspondent's own page that this guard
    # refuses must not count as "the correspondent was written", or a
    # genuinely misrouted sibling write would be logged instead of prevented.
    # Nothing is written in this pass.
    _field_admitted: list[int] = []
    for _update_idx, (_update_path, _update_content) in enumerate(pending_updates):
        _update_meta, _ = parse_frontmatter(_update_content)
        _update_admitted, _ = guard_entity_field_constraints(
            _wres.store,
            _update_path.name,
            _update_content,
            _update_meta or {},
            source="tier3-merge",
            location=_wres.location,
            private_ref=private_ref(guard),
        )
        if not _update_admitted:
            result.field_constraint_rejected += 1
            result.retain_raw |= private_ref(guard) is not None  # nothing was parked
            continue
        _current = _storage.dir_view(_update_path.parent).pages.read(_update_path.name)
        _shrunk = refuse_merge_that_drops_page(
            None if _current is None else _current.decode("utf-8"),
            _update_content,
            source_ref=raw.ref if raw else "",
            source_text=raw.content if raw else "",
            page_name=_update_path.name,
        )
        if _shrunk is not None:
            # The block names the page the way every contradiction block does,
            # and keeps its own copy of the text.
            _kept = _shrunk.conflicting_claims
            attach_contradiction_writeback_copy(
                _shrunk,
                existing_path=_update_path,
                store=_wres.store,
                observations="",
                existing_body="",
                location=_wres.location,
            )
            _shrunk.conflicting_claims = _kept
            escalations.append(_shrunk)
            if raw is None:
                result.retain_raw = True
                result.refused_otherwise = True
            continue
        _field_admitted.append(_update_idx)

    # Issue athenaeum#1949: now ask whether this file's updates are going
    # where its own frontmatter says they should. A one-correspondent
    # conversation summary names its correspondent, and that correspondent
    # resolves uniquely through the SAME `email -> uid` lookup the corrections
    # path uses (athenaeum#858/#884) -- so the compile already has a reliable
    # answer for which page the note belongs on and simply never consulted it.
    # A file naming no correspondent, or one whose address does not resolve
    # uniquely, yields an inactive verdict and nothing below changes: the
    # guard cannot touch ordinary intake.
    _route = classify_route(
        correspondent_uid=resolved_correspondent_uid(
            raw,
            index=index,
            store=_wres.store,
            location=_wres.location,
            config=config,
            excluded_index=excluded_index,
        ),
        pending_updates=pending_updates,
        updated_uids=updated_uids,
        admitted=_field_admitted,
        raw=raw,
    )
    for _reason in _route.reasons:
        # Logged with its reason either way (AC1) -- the ledger row below is
        # the durable half, this is the operator-visible half.
        log.warning("  Routing divergence (%s): %s", raw.ref if raw else "?", _reason)
    if _route.asks and raw is not None:
        escalations.append(route_question(raw, _route, parked(raw.content, raw.ref)))
    elif _route.prevented and raw is not None:
        escalations.append(
            EscalationItem(
                raw_ref=raw.ref,
                entity_name=_route.correspondent_uid,
                conflict_type="ambiguous",
                description=(
                    f"Refused {len(_route.prevented)} update(s) from {raw.ref} to a "
                    f"person page other than the correspondent's "
                    f"({_route.correspondent_uid}), whose own page received no "
                    "write at all. Reasons: " + "; ".join(_route.reasons)
                    + f"\n\nThe note:\n\n{parked(raw.content, raw.ref)}"
                ),
            )
        )

    progress = None if raw is None else progress_of(raw, _wres.store, _wres.location)

    def _ask(
        items: list[EscalationItem], to_come: Sequence[WikiEntity] = ()
    ) -> list[EscalationItem]:
        """Tier 4: put those of *items* in the queue that no earlier run asked. The pages of
        *to_come* are not written yet."""
        fresh = items if progress is None else progress.unasked(items)
        asked = about_pages_to_come(fresh, to_come)
        if guard is not None:  # their text goes on the card (athenaeum#4490)
            asked = guard.redact(asked)
            if progress is not None:  # the one question that stands for them
                asked = progress.unasked(asked)
        items = asked
        if items and raw is not None:
            items = for_the_public_queue(
                store,
                settings,
                items,
                note=raw.ref,
                made=new_entities,
                changed=[*updated_uids],
                private_names=private_names if progress is None
                else {*private_names, *progress.private_names},
                index=index,
                location=_wres.location,
                gave=gave,
            )
        if items:
            # The caller's resolved config, or the one of the knowledge root, so that the
            # auto-apply lane (issue athenaeum#156) sees the operator's settings.
            tier4_escalate(
                items,
                wiki_root / "_pending_questions.md",
                config=config if config is not None else load_config(knowledge_root),
                store=store,
            )
        if progress is not None:
            progress.asked([*fresh, *asked], items, private=items != asked)
        return asked

    # athenaeum#4490, athenaeum#4562: before any page is written, so that a card or a
    # question that cannot be saved leaves every page as it was.
    escalations = _ask(escalations, new_entities)

    _admitted_updated_uids: list[str] = []
    _uids_from_before: list[str] = []
    _prevented_uids: list[str] = []
    for _update_idx in _field_admitted:
        _update_path, _update_content = pending_updates[_update_idx]
        if _update_idx in _route.prevented:
            # Issue athenaeum#1949: the misroute shape. Refused BEFORE the
            # write, so the unrelated person's page is left byte-for-byte
            # untouched and the update is never counted in `result.updated`
            # -- same posture as the type/field-constraint guard above.
            result.misrouted_updates_prevented += 1
            if _update_idx < len(updated_uids):
                _prevented_uids.append(str(updated_uids[_update_idx]).strip())
            continue
        if progress is not None and progress.has_text(_update_path):
            log.info("  An earlier run wrote this note to its page: %s", _update_path.name)
            result.handled_no_op = True  # so the note is not taken for a dropped one
            if _update_idx < len(updated_uids):
                _uids_from_before.append(updated_uids[_update_idx])
            continue
        # Issue athenaeum#2621: a page on a read-only mount is never rewritten.
        _ro_refusal = refuse_read_only_write(
            _update_path, knowledge_root, config, op="compile update"
        )
        if _ro_refusal is not None:
            log.warning("  Refused (read-only surface): %s", _ro_refusal)
            _retain_raw_on_read_only(result, ReadOnlySurfaceError(_ro_refusal))
            continue
        if guard is not None and not guard.may_write(_update_path, _update_content):
            _retain_on_label_change(result, raw, _update_path)
            continue
        _held = hold_counts()
        if not admit_page_write(
            _wres.store, _update_path, _update_content, index=index, config=config,
            source="tier3-merge", location=_wres.location,
        ):
            result.store_link_rejected += 1
            result.retain_raw = True  # a refused page must not consume its raw
            result.refused_otherwise |= hold_counts() == _held
            continue
        if guard is not None:
            _on_page = _storage.dir_view(_update_path.parent).pages.read(_update_path.name)
            _update_content = keep_pointers(
                None if _on_page is None else _on_page.decode("utf-8", "replace"),
                _update_content,
            )
        if progress is not None:
            progress.writing(_update_path, _update_content)
        write_page_text(_update_path, _update_content)
        if progress is not None:
            progress.wrote(_update_path)
        result.pages_written += 1
        if _update_idx < len(updated_uids):
            _admitted_updated_uids.append(updated_uids[_update_idx])

    # Issue athenaeum#1462: uids this call actually WROTE (never a
    # type-rejected create, nor a field-constraint-rejected merge — see the
    # ``continue``s above/below), for the adapter-provenance ledger call at
    # the end of this function.
    _written_uids: list[str] = [*_uids_from_before, *_admitted_updated_uids]

    # Issue athenaeum#1948: the person pages this call actually created, for
    # the correspondent-contact recording after the create loop. Person-typed
    # only, and populated only after a create survives both write-boundary
    # guards — a refused page must never acquire a contact record.
    _created_people: list[WikiEntity] = []

    # Issue athenaeum#1576: stamp compile-time ``related:`` edges onto the
    # pages this call is about to create. Placed HERE, immediately before the
    # write loop and after the merge writes above, for three reasons:
    #
    # * this is the single write boundary for newly-created entities, shared
    #   by process_one's clean-completion and over-budget partial-progress
    #   paths, so both get edges or neither does;
    # * the index reflects the wiki as it stands, which is what makes every
    #   proposed edge point at a page that already exists (athenaeum#1576 AC5:
    #   compilation writes edges going forward, nothing is backfilled);
    # * it runs before ``entity.render()`` below, so the edges land in the
    #   bytes that the schema/type/field-constraint guards actually validate,
    #   rather than being appended to a page that already passed them.
    #
    # Purely deterministic and offline -- no LLM call, no network, no metered
    # spend (athenaeum#1576 AC6). Existing ``related:`` rows (the oversize-split
    # ``split-from``/``split-into`` pairs) are preserved, never replaced.
    step = phase_clock()
    stamp_related_edges(
        new_entities,
        relatedness_run_index(_wres.store, location=_wres.location),
        keep_out=lambda e: belongs_in_a_private_place(
            _wres.store, config, parse_frontmatter(e.render())[0], location=_wres.location
        ),
    )
    log_slow_step("entity/related-page-index", step)

    # Resolve each entity's target surface up front (athenaeum#2618): a class
    # mapped to a non-indexed surface raises BEFORE any create is written.
    _page_config = config if config is not None else load_config(knowledge_root)
    # A class mapped to a READ-ONLY surface (athenaeum#2621) is refused per
    # entity instead: nothing is written for it, the raw is retained and the
    # refusal counted; the other entities in the file are unaffected.
    _create_roots: list[Path | None] = []
    _create_vaults: list[str | None] = []
    for _e in new_entities:
        try:
            _dest = destination_for_new_entity(_e, _page_config, store)
            _create_roots.append(_dest.root)
            # athenaeum#3174: a page of a type routed to a vault is looked up
            # in that vault only; a name already held there is an update, not
            # a second page, so nothing is created and the raw is kept.
            if vault_page_exists(
                _dest, _e.name, reader=content_reader_for(knowledge_root, _page_config)
            ):
                log.warning("  Refused (page already in vault %s)", _dest.vault)
                result.retain_raw = True
                result.skipped.append(PRIVATE_PAGE_EXISTS)
                result.refused_otherwise = True
                _create_vaults.append(None)
                _create_roots[-1] = None
            else:
                _create_vaults.append(_dest.vault)
        except ReadOnlySurfaceError as _exc:
            _retain_raw_on_read_only(result, _exc)
            _create_roots.append(None)
            _create_vaults.append(None)

    for entity, _create_root, _create_vault in zip(new_entities, _create_roots, _create_vaults):
        if _create_root is None:
            continue
        page_path = _create_root / entity.filename
        if guard is not None and guard.note_changed():
            _retain_on_label_change(result, raw, page_path)
            continue
        rendered = entity.render()
        if guard is not None:
            rendered = guard.label_new_page(rendered)
        # Schema-gate the LLM-produced entity before write. Re-parse the
        # rendered frontmatter so the validator sees exactly the bytes
        # that would land on disk — this round-trip catches YAML-render
        # quirks (numeric coercion, quoting drift, key reordering edge
        # cases) that a direct dict-validate would miss. Deliberate; do
        # NOT collapse to validating ``entity`` directly without first
        # re-parsing ``rendered``.
        rendered_meta, _ = parse_frontmatter(rendered)
        validate_wiki_meta(
            rendered_meta,
            declared_types=resolve_admitted_wiki_types(_wres.store, location=_wres.location),
            off_page=off_page_fields(config),
        )
        # Write-boundary type guard (issue athenaeum#1196): a backstop BEHIND
        # validate_wiki_meta's UserWarning-only check above — a type outside
        # declared ∪ KNOWN_TYPES is refused here regardless of whether any
        # upstream clamp (tier0_passthrough / parse_tier2_entities) already
        # should have caught it. The rejected write is parked under
        # wiki_root/_type_rejected/ and ledgered, never applied to wiki/, and
        # never counted in result.created.
        if not guard_entity_write_type(
            _wres.store,
            entity.filename,
            rendered,
            rendered_meta,
            source="tier3-create",
            location=_wres.location,
            private_ref=private_ref(guard),
        ):
            result.type_rejected += 1
            result.retain_raw |= private_ref(guard) is not None
            continue
        # Write-boundary field-constraint guard (issue athenaeum#1416),
        # same shape as the type guard immediately above: a declared
        # per-type field constraint (e.g. an operator's "no personal
        # address on a company page" rule) is checked against the
        # LLM-produced entity's ACTUAL rendered frontmatter, not merely
        # prompted for — this is what makes the writer constrained rather
        # than just biased (AC5). A deployment with no declared
        # field-constraints.md pays one fast no-op check and never parks
        # anything. The rejected write is parked under
        # wiki_root/_field_constraint_rejected/ and ledgered, never
        # applied to wiki/, and never counted in result.created.
        (
            _create_admitted,
            _create_violations,
        ) = guard_entity_field_constraints(
            _wres.store,
            entity.filename,
            rendered,
            rendered_meta,
            source="tier3-create",
            location=_wres.location,
            private_ref=private_ref(guard),
        )
        if not _create_admitted:
            result.field_constraint_rejected += 1
            result.retain_raw |= private_ref(guard) is not None
            log.info(
                "  Refused (field constraint): %s -- %d violation(s)",
                "a vault page" if _create_vault else entity.name,
                len(_create_violations),
            )
            continue
        _ro_refusal = refuse_read_only_write(
            page_path, knowledge_root, config, op="compile create"
        )
        if _ro_refusal is not None:
            _retain_raw_on_read_only(result, ReadOnlySurfaceError(_ro_refusal))
            continue
        # Store-boundary link guard (athenaeum#2619): refuse a page that links
        # to a page on a more private surface than the one it lands on.
        _held = hold_counts()
        if not admit_page_write(
            _wres.store,
            page_path,
            rendered,
            index=index,
            config=config,
            source="tier3-create",
            location=_wres.location,
        ):
            result.store_link_rejected += 1
            result.retain_raw = True  # a refused page must not consume its raw
            result.refused_otherwise |= hold_counts() == _held
            continue
        if progress is not None:
            progress.writing(page_path, rendered)
        write_page_text(page_path, rendered)
        if progress is not None:
            progress.wrote(page_path)
        result.pages_written += 1
        if _create_vault is None:
            index.register(entity, root=_create_root)
        else:
            note_vault_page(_create_vault)  # never in the main name index
        result.created.append(entity)
        _written_uids.append(entity.uid)
        if str(entity.type).strip().casefold() == PERSON_ENTITY_TYPE:
            _created_people.append(entity)
        if _create_vault is None:
            log.info("  Created: %s → %s", entity.name, entity.filename)
        else:  # athenaeum#3174: a vault page's title and file name are not logged
            log.info("  Created: 1 page in vault %s", _create_vault)

    # Issue athenaeum#1948: now that every create for this file has either
    # landed or been refused, record the correspondent's address (if the raw
    # note named one) on the person page that was created for them. Placed
    # HERE rather than inside the loop above for two reasons: the ambiguity
    # check needs to see ALL the person pages this file created before it can
    # say whether exactly one of them is the correspondent, and a page
    # refused by the type/field-constraint guards above must never get a
    # contact record (it is not in `_created_people`, so it cannot). Any
    # question it raises is asked right after it.
    _late: list[EscalationItem] = []
    record_correspondent_contact(
        result,
        raw=raw,
        created_people=_created_people,
        escalations=_late,
        store=_wres.store,
        location=_wres.location,
        knowledge_store=store,
        index=index,
        config=config,
        excluded_index=excluded_index,
    )
    escalations = [*escalations, *_ask(_late)]

    # Issue athenaeum#1462: ledger the source-object <-> page join for every
    # uid this call just wrote, from the raw record's own frontmatter. A
    # no-op when `raw` is absent (see this function's docstring) or the raw
    # file's source has no declared id-key convention
    # (`adapter_provenance.SOURCE_OBJECT_ID_KEYS`) — see that module for the
    # full mechanism this closes over :func:`athenaeum.tiers.tier3_create`'s
    # fixed-field write path. The ledger is in the store of this knowledge root
    # (athenaeum#3662), opened only for a source that can have provenance.
    if raw is not None and _written_uids and raw.source in SOURCE_OBJECT_ID_KEYS:
        try:
            _provenance_store = store
        except (StorageConfigError, BackendError) as exc:
            # Fail-open like the ledger write itself: an audit trail never breaks a compile.
            log.warning("adapter-provenance: store not opened, nothing recorded: %s", exc)
        else:
            record_adapter_provenance_for_pages(
                raw.source,
                raw.ref,
                raw.content,
                _written_uids,
                store=_provenance_store,
            )

    # Issue athenaeum#2468 removed the durable per-file `raw ref -> written
    # uid(s)` compile-route ledger this call site used to write (issue
    # athenaeum#1949's `compile_routing.record_compile_route`) -- nothing
    # outside its own tests ever read it. `classify_route`'s routing GUARD
    # above (which admits/prevents/logs each update) is unchanged; only the
    # durable row is gone.

    result.updated.extend(_admitted_updated_uids)
    result.escalated.extend(escalations)
    # Issue athenaeum#1248: derived from the escalations just folded in
    # above, by conflict_type — see ProcessingResult.oversize_log_demoted's
    # docstring for why this is derived rather than an independent counter
    # threaded through tier3_derive_actions's return tuple. Issue
    # athenaeum#2550 removed the sibling oversize_suppressed/oversize_split
    # counting that used to sit here.
    result.oversize_log_demoted += sum(
        1 for _e in escalations if _e.conflict_type == "oversize_log_demote"
    )


@_under_call_config
def process_one(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade = MISSING,
    client: LLMBackend | None = MISSING,
    valid_types: list[str] = MISSING,
    valid_tags: list[str] = MISSING,
    valid_access: list[str] = MISSING,
    dry_run: bool = False,
    usage: TokenUsage | None = None,
    config: dict[str, object] | None = None,
    excluded_index: ExcludedRecordIndex | None = None,
    *,
    max_api_calls_for_file: int | None = None,
    max_runtime_for_file: float | None = None,
    calls_before_file: int = 0,
    started_at_file: float | None = None,
    before_classify: "Callable[[], None] | None" = None,
    write_client: LLMBackend | None = None,
    never_ingest_manifest: AuthorityManifest | None = None,
    relevance_policy: RelevancePolicy | None = None,
    person_registry: PersonRegistry | None = None,
    audit_hook: "Callable[[str, Path, dict[str, Any], str], object] | None" = None,
    wiki_location: str | None = None,
) -> ProcessingResult:
    """Process a single raw file through all tiers.

    *store* is the open store of the knowledge root and *wiki_location* the location
    of it that is compiled into, ``None`` for the default one (athenaeum#3919). The
    Tier 0 passthrough, upsert and bounce writes, the raw move, the amendment proposals
    and the Tier-3 page writes are gated and screened by it, and the per-file
    attribution context reads the knowledge root through it.

    ``audit_hook`` (issue athenaeum#1627): passed straight through to
    :func:`~athenaeum.tiers.tier3_derive_actions`, which calls it for an
    ``update`` action's TARGET page immediately before merging into it. Build
    one via :meth:`athenaeum.librarian.RunContext.build_audit_hook` — a plain closure, not a
    direct import, deliberately: :mod:`athenaeum.tiers` cannot import
    :mod:`athenaeum.audit_on_touch` at all (that module imports
    :mod:`athenaeum.audit`, which imports :mod:`athenaeum.batch`, which
    imports :mod:`athenaeum.tiers` — a direct edge would close that cycle,
    see ``tier3_derive_actions``'s own docstring). ``audit_hook=None`` (every
    pre-athenaeum#1627 caller) disables the hook entirely.

    ``client`` serves Tier 2 (:func:`tier2_classify` — the ``classify``
    knob). ``write_client`` (issue athenaeum#841) serves Tier 3
    (:func:`tier3_derive_actions` — the ``write`` knob); ``None`` (every
    pre-athenaeum#841 caller) falls back to *client*, preserving the old
    single-client behavior byte-for-byte.

    ``config`` is the resolved athenaeum.yaml dict (issue athenaeum#232) — it routes
    the ``models:`` section to the Tier 2/3 calls. ``None`` (legacy/test
    callers) keeps env > code-default model resolution.

    ``excluded_index`` is the compile run's shared
    :class:`~athenaeum.pii.ExcludedRecordIndex` (issue athenaeum#883). This function
    does not use it itself — it only threads it to :func:`tier0_bounce_mark`,
    which is the one tier that writes to an excluded surface. It is built once
    for the whole ``ctx.raw_files`` loop ABOVE this function, so the
    O(corpus) contacts scan is paid once per run rather than once per
    conforming bounce note. ``None`` keeps the unindexed per-call behaviour.

    ``max_api_calls_for_file`` / ``max_runtime_for_file`` / ``calls_before_file`` /
    ``started_at_file`` (issue athenaeum#898) are this file's per-file LLM-call and
    wall-clock bound, checked AFTER Tier 3's LLM-call phase
    (:func:`tier3_derive_actions`) completes but BEFORE any of this file's
    writes start — see :class:`~athenaeum.models.RawFileOverBudgetError`'s
    docstring for why the check has to sit exactly there.
    ``max_api_calls_for_file=None`` / ``max_runtime_for_file=None`` (the
    default, and what every caller other than the entity-loop passes)
    disables the respective check — unbounded, matching pre-athenaeum#898
    behaviour. ``calls_before_file`` is ``usage.api_calls`` and
    ``started_at_file`` is ``time.monotonic()``, both snapshotted by the
    caller at the moment THIS file started, so the deltas measured here are
    this file's own spend, not the phase's running total.

    Issue athenaeum#2216: an :class:`~athenaeum.pii_attribution.AttributionContext`
    is built HERE, once per raw file, reusing the ``index``/``excluded_index``
    this call already has in hand (no second O(corpus) scan), and threaded to
    :func:`~athenaeum.tiers.tier3_derive_actions` so the prose-compile scrub
    runs on the synchronous transport too — the same context-build shape
    :func:`athenaeum.batch.process_batch_run` uses for the batch transport,
    just at this function's own per-file granularity rather than once per run.

    Raises :class:`~athenaeum.sensitivity_routing.SensitivityRoutingError`
    (issue athenaeum#1025, uncaught — the caller's existing generic
    exception handling covers it) when ``sensitivity.routing`` is enabled
    and a detected sensitive value in ``raw.content``'s body cannot be
    safely routed/redacted. See :func:`athenaeum.storage.value_routing.screen_raw_for_read`.

    ``never_ingest_manifest`` (issue athenaeum#968) is the authority manifest
    loaded ONCE for the whole ``ctx.raw_files`` loop, same threading shape as
    ``excluded_index`` above. Checked HERE, at the per-file COMPILE choke
    point, deliberately never at discovery -- :func:`athenaeum.intake.
    discover_raw_files`'s return value must stay byte-identical for
    ``backlog_price_sheet.py`` / ``ordinary_night_table.py`` (issue athenaeum#713,
    held pending an operator decision), which call it directly for their own
    backlog counts. ``None`` (every pre-athenaeum#968 caller, and any caller that
    does not thread a manifest) disables the check entirely -- matching an
    empty/absent ``never_ingest_classes`` manifest key exactly.
    """
    require_given(
        "process_one",
        client=client,
        valid_types=valid_types,
        valid_tags=valid_tags,
        valid_access=valid_access,
    )
    _wres, wiki_root, knowledge_root = compile_wiki(store, wiki_location)
    effective_write_client = write_client if write_client is not None else client
    result = ProcessingResult(raw_file=raw)

    # --- Sensitivity routing (issue athenaeum#1025; design note
    # docs/design/sensitivity-value-routing.md, the standing filter at raw-sweep
    # intake — slice 4/4, wiring slices 2/3's already-tested mechanism in).
    # Runs FIRST, before Tier 0's passthrough write and before Tier 1/2/3
    # read `raw.content` at all (§0/§1/§4) — this is the ONE dispatch point
    # every tier passes through (verified in the design note's spike:
    # tier0_passthrough, tier1_programmatic_match, and both LLM exposures —
    # Tier 2's classify prompt, Tier 3's `raw.content[:2000]` fallback
    # observation — all read this same in-memory `RawFile.content`), so one
    # hook here is structurally sufficient for all four tiers. Scoped to the
    # BODY only, never the frontmatter block (§4's YAML-safety argument):
    # ``preamble`` below is the untouched slice up to and including the
    # frontmatter delimiter (or the whole string, unstructured raw with no
    # frontmatter at all), spliced back onto the redacted body so a routed
    # value's substitution can never corrupt frontmatter. Fails closed by
    # construction (§6/AC10): a `SensitivityRoutingError` propagates out of
    # this function uncaught, straight into the entity-tier sweep loop's
    # existing generic exception handler — unmodified by this slice — which
    # already leaves the raw file untouched on disk and writes no wiki page
    # for it. Skipped under `dry_run`, matching every other side-effecting
    # Tier-0 step below (`tier0_passthrough`/`tier0_handle_upsert`/
    # `tier0_bounce_mark` all take a `dry_run` flag and avoid writes) — a
    # vault record is itself a disk write this preview mode must not make,
    # and `dry_run`'s own early return before Tier 2/3 (below) means no LLM
    # call is at risk from skipping this either way.
    raw_meta, raw_body = parse_frontmatter(raw.content)
    # Issue athenaeum#1109: snapshot the raw's OWN populated source handles (if any)
    # before anything downstream touches raw_meta/raw_body, so the Tier 2/3
    # write path below can verify they actually reach frontmatter and not
    # just page-body prose. `{}` for the overwhelming majority of raws that
    # carry no source handle at all.
    incoming_handles = collect_handles(raw_meta)
    if not dry_run:
        # athenaeum#3168: routes free-text values and drops fields a `to: []`
        # rule discards, in one helper shared with the batch transport. The raw
        # file on disk is not touched, so a dropped file nobody adopted reaches the
        # tiers screened too (athenaeum#3523: the storage package's read screen).
        raw_meta, raw_body = _storage.screen_raw_for_read(
            raw, config=config, knowledge_root=knowledge_root
        )
        incoming_handles = collect_handles(raw_meta)

    # athenaeum#4490: built before any gate changes the text, so that the card of a
    # stricter note holds every item of it.
    guard = guard_for(
        raw,
        _wres.store,
        cast("dict[str, Any] | None", config),
        root=knowledge_root,
        location=_wres.location,
    )

    # Sticky intake access (issue athenaeum#320 §5): an `access:` stamped on the raw
    # file at remember() time by the intake screener is CALLER-AUTHORITATIVE —
    # it must survive compile onto the wiki page, not be re-guessed by the LLM
    # tiers (which classify access from scratch and can drop or widen it). Read
    # from the frontmatter parsed above, before the self-resolving-claims
    # mutation below touches raw._content again. Tier 0 already honors raw
    # `access:` verbatim; this pins the same guarantee onto the Tier-2/3 LLM
    # path for the unstructured medical notes that never reach Tier 0. Empty
    # when the raw carries none.
    sticky_access = note_access(raw.content)

    # Issue athenaeum#968: the never-ingest class gate, entity tier. A no-op
    # unless a manifest was threaded in AND it declares at least one
    # never_ingest_classes entry -- dark by default, identical contract to
    # the auto-memory gate. A refused file is excluded from compilation this
    # run and ledgered ids-only to ``_never_ingest_refusals.jsonl``; it is
    # NEVER deleted from disk (see ``athenaeum.never_ingest``'s module
    # docstring) and is simply re-evaluated (and, if still matching,
    # re-refused) idempotently the next run.
    if never_ingest_manifest is not None and never_ingest_manifest.never_ingest_classes:
        ni_refusal = check_and_refuse(
            raw_meta,
            raw_body,
            manifest=never_ingest_manifest,
            origin_scope=raw.source,
            filename=raw.path.name,
            tier=NEVER_INGEST_TIER_ENTITY,
            cache_dir=resolve_cache_dir(None),
            dry_run=dry_run,
        )
        if ni_refusal is not None:
            result.skipped.append(f"never-ingest:{ni_refusal.class_slug}")
            # Issue athenaeum#2363: the "NEVER deleted from disk" promise above
            # was previously undermined downstream -- a normal return with
            # only ``skipped`` set is exactly what the entity loop's unlink
            # branch treats as "safe to delete". ``retain_raw`` keeps the
            # file on disk; ``retain_raw_by_design`` tells the entity loop
            # this retention is the permanent, by-design outcome (see
            # ``athenaeum.never_ingest``'s module docstring) rather than a
            # transient failure to track toward the stuck-file threshold.
            result.retain_raw = True
            result.retain_raw_by_design = True
            return result

    # Issue athenaeum#2644: the relevance-policy gate. Deterministic -- declared
    # type/tags/uid only, no LLM -- and ahead of every tier, so the Tier-0
    # passthrough / structured-upsert paths (which never reach an LLM) are
    # stopped too. The SAME ``gate_raw_content`` call sits in
    # ``batch.process_batch_run``. A raw the policy covers WHOLE is consumed
    # like any other nothing-created raw (skipped reason -> drop ledger, raw
    # deleted by the entity loop); a MIXED raw continues with only its
    # uncovered items. ``None``/empty policy: skipped entirely.
    # athenaeum#3168: page types a `to: []` rule discards are not captured; the
    # same gate that applies the policy answers it, so the gate runs for them too.
    _discarded_types = discarded_page_types(config)
    if (relevance_policy is not None and relevance_policy.rules) or _discarded_types:
        gate = gate_raw_content(
            relevance_policy,
            raw.content,
            jsonl=raw.path.suffix.lower() == ".jsonl",
            discarded=_discarded_types,
        )
        if gate.fully_dropped:
            result.skipped.append(gate.reason)
            return result
        if gate.drops:
            result.relevance_drops.extend(gate.drops)
            raw._content = gate.kept_content
            raw_meta, raw_body = parse_frontmatter(raw.content)
            incoming_handles = collect_handles(raw_meta)
            sticky_access = note_access(raw.content)


    # --- Tier 0: passthrough for pre-structured raw-intake ---
    # When upstream producers already emit valid wiki-schema frontmatter,
    # promote verbatim without LLM classification. Preserves custom
    # namespaces the LLM tiers would otherwise drop.
    passthrough = tier0_passthrough(
        raw,
        index,
        _wres.store,
        valid_types,
        dry_run=dry_run,
        person_registry=person_registry,
        location=_wres.location,
    )
    if passthrough is not None:
        log.info(
            "  T0 passthrough: %s → %s",
            passthrough.name,
            passthrough.filename,
        )
        result.created.append(passthrough)
        return result

    # --- Tier 0 (structured upsert): a raw of a type configured under
    # `librarian.structured_upsert` whose uid already resolves is merged onto
    # that page section-by-section (issue athenaeum#2360). Inert (returns None)
    # for every unconfigured type. A configured-type raw that cannot be
    # applied is REFUSED: recorded as skipped, left on disk, and never passed
    # on to the uid-bind path or the LLM tiers.
    su_outcome = tier0_structured_upsert(
        raw, index, _wres.store, valid_types, config=config, dry_run=dry_run,
        location=_wres.location,
    )
    if su_outcome is not None:
        if su_outcome.status == STRUCTURED_UPSERT_REFUSED:
            result.skipped.append(su_outcome.skipped_label)
            result.retain_raw = True
            if su_outcome.field_group_misfits and not dry_run:
                # Issue athenaeum#2197: a declared single-valued field-group
                # misfit also raises, or grows, ONE schema-amendment
                # proposal per (page type, field group) shape in the
                # pending-decisions queue -- never a migration, never a
                # config write (see athenaeum.schema_amendment_proposals's
                # module docstring). Gated on `dry_run` (post-merge review
                # of athenaeum#2197): a read-only preview must not append to
                # the on-disk proposal ledger or create a visible pending
                # decision, mirroring every other side-effecting write this
                # function already guards the same way.
                record_field_group_misfits(
                    su_outcome.field_group_misfits,
                    store=_wres.store,
                    location=_wres.location,
                    uid=su_outcome.uid,
                )
        elif su_outcome.status == STRUCTURED_UPSERT_APPLIED:
            result.updated.append(su_outcome.uid)
        return result

    # --- Tier 0 marks: handle upsert, bounce mark, bounce verdict, do-not-email.
    # One function, shared with the batch transport (athenaeum#4298).
    marked = tier0_marks(
        raw,
        index,
        _wres.store,
        valid_types,
        config=config,
        dry_run=dry_run,
        person_registry=person_registry,
        excluded_index=excluded_index,
        location=_wres.location,
    )
    if marked is not None:
        if marked.refusal is not None:
            return _retain_raw_on_read_only(result, marked.refusal)
        if marked.uid:
            result.updated.append(marked.uid)
        else:
            # Issue athenaeum#2609 (Seer review, PR athenaeum#2639): the note is
            # already on a page or on the contacts surface, so this is not data
            # loss. See ``ProcessingResult.handled_no_op``'s docstring.
            result.handled_no_op = True
        return result

    # --- uid bind (issue athenaeum#1982): an explicit top-level `uid:` on raw
    # intake binds the merge target directly and takes precedence over EVERY
    # tier below that would otherwise resolve by name -- the tier-0
    # person-registry consult just below (by name/alias, via
    # :func:`athenaeum.identity_resolution.match_person_mentions`),
    # :func:`athenaeum.tiers.tier1_programmatic_match` (raw-content
    # word-boundary scan against the wiki index's name/alias keys), and the
    # tier-2/3 create-name gate's own name/meaning-based resolver
    # (:func:`athenaeum.tiers.gate_create_name_classifications` ->
    # :func:`athenaeum.tiers.validate_create_name`). All three resolve by
    # NAME; none of them ever consults a raw file's own ``uid:``
    # declaration -- which is why a generic bare-first-name draft whose
    # target page's alias was deliberately dropped (so name resolution no
    # longer reaches it) escalated as ambiguous instead of landing on the
    # page it actually named.
    #
    # Deterministic and LLM-free: a plain :meth:`~athenaeum.models.
    # EntityIndex.get_by_uid` lookup decides WHICH page this binds to, no
    # classify/confirm call is made for the binding decision itself. When it
    # resolves, this file's merge target is already settled, so the
    # person-hint consult, tier1 match, and tier2 classify/create-name-gate
    # below are skipped entirely for this file (every one of them is gated
    # on ``uid_bound_action is None``) -- the write itself still goes
    # through Tier 3's ordinary write-merge LLM call below, exactly like a
    # tier1-matched update does.
    uid_bind_value = str(raw_meta.get("uid", "") or "").strip() or answered_page(
        raw, _wres.store, config
    )
    uid_bound_action: EntityAction | None = None
    if uid_bind_value:
        uid_bind_value = page_uid(
            uid_bind_value,
            lambda wanted: index.get_by_uid(wanted) is not None,
            store=store,
            config=config,
            location=wiki_location,
        )
        bound_path = index.get_by_uid(uid_bind_value)
        if bound_path is not None and path_exists(bound_path):
            bound_meta, _ = parse_frontmatter(read_text(bound_path))
            bound_name = str((bound_meta or {}).get("name", "") or "").strip()
            file_name = str(raw_meta.get("name", "") or "").strip()
            # AC3: the merge still binds by uid even when the names differ --
            # only a mismatch COUNTER is recorded, never a refusal.
            if file_name and bound_name and file_name.casefold() != bound_name.casefold():
                result.uid_bind_mismatch += 1
                log.info(
                    "  uid-bind: %s declares name=%r but bound uid=%s is "
                    "named %r -- binding by uid anyway (issue athenaeum#1982)",
                    raw.ref,
                    file_name,
                    uid_bind_value,
                    bound_name,
                )
            result.uid_bound += 1
            log.info(
                "  uid-bind: %s -> %s (matched by uid=%s, name resolution skipped)",
                raw.ref,
                bound_path.name,
                uid_bind_value,
            )
            if dry_run:
                log.info(
                    "  [DRY RUN] uid-bind matched %s -- LLM tiers skipped",
                    bound_path.name,
                )
                return result
            raw._content = flag_self_resolving_claims(raw.content)
            uid_bound_action = EntityAction(
                kind="update",
                name=bound_name or file_name,
                entity_type="",
                tags=[],
                access="",
                existing_uid=uid_bind_value,
                observations="",
            )
            _excerpt, _left = note_excerpt(raw.content, bound_name or file_name)
            uid_bound_action.observations = _excerpt
            follow_folds([uid_bound_action], index)
            mark_namesakes([uid_bound_action], raw.content, index, person_registry)
            uid_left_out = {uid_bound_action.name: _left}
        else:
            # AC2: the uid names no existing page -- fall back to today's
            # name resolution below, and record the miss so the run summary
            # (and its durable ledger copy) show it rather than silently
            # dropping back to pre-athenaeum#1982 behaviour unremarked.
            result.uid_bind_unresolved += 1
            log.info(
                "  uid-bind: %s declares uid=%s but no existing page matches "
                "-- falling back to name resolution (issue athenaeum#1982)",
                raw.ref,
                uid_bind_value,
            )

    # Declared once, ahead of the branch, so mypy sees one binding each
    # (not a redefinition) across the uid-bound fast path and the ordinary
    # name-resolution path below -- both assign these, never re-annotate.
    actions: list[EntityAction]
    address_escalations: list[EscalationItem]
    hint_decisions: dict[str, tuple[str, str]]
    private_names: set[str] = set()
    #: Those of them that hide the questions of the note.
    hiding: set[str] = set()
    if uid_bound_action is not None:
        actions = [uid_bound_action]
        address_escalations = left_out_escalations(actions, uid_left_out, raw.ref)
        # The uid says whose page the note is for, not whom a request not to be emailed is
        # about (athenaeum#4589).
        address_escalations += address_questions([], raw, look_up=rights_of(raw).may_read())
        hint_decisions = {}
    else:
        # --- Tier 0 (person-registry consult): resolve a mention of an
        # EXISTING type: person record via the consult-only registry into a
        # HINT for the reasoning tiers, LLM-free (issue athenaeum#1866).
        #
        # Reassessed for athenaeum#1597 AC1's follow-on (tier1 restored to
        # matching persons -- DEMOTED_NAME_MATCH_TYPES removed). This step's
        # ORIGINAL rationale -- "runs before Tier 1 because Tier 1 no longer
        # matches person names at all" -- is now stale: tier1 CAN match a
        # person page again. KEPT ANYWAY, deliberately, for a measured reason,
        # not by default: on today's UNMIGRATED corpus (person pages still
        # living under wiki_root, pre-athenaeum#1247) this step and tier1 both
        # match against the SAME underlying data (a person page's `name`/
        # `aliases` fields), using the identical literal-substring mechanism
        # (:func:`athenaeum.identity_resolution.match_person_mentions` here,
        # :func:`athenaeum.tiers.tier1_programmatic_match` there), so running
        # this step first and folding its hit into a hint (rather than letting
        # tier1 re-discover the identical uid moments later) costs nothing —
        # see the filtering of `matched` immediately below, which is what keeps
        # tier1 from double-dispatching the same uid as an unconditional
        # `raw.content[:2000]` update.
        # Revisit if either changes: athenaeum#1247 relocates person pages out
        # of `wiki_root` (this step's `person_registry` root and tier1's
        # `EntityIndex` root would then diverge), or a caller ever runs the
        # entity pipeline with `person_registry=None` (this step never engages,
        # and tier1 restoration becomes the only remaining match path).
        #
        # Issue athenaeum#1866: this step used to attribute a bounded excerpt to
        # the matched page directly and RETURN — a raw file it claimed was
        # claimed whole, and no other entity that same file mentioned was ever
        # tier1/2/3-processed on that run. It now builds a HINT list and falls
        # through: the tier-2 classifier (which already reads the whole file on
        # the classify model, per issue athenaeum#1866's motivation) decides,
        # per candidate, whether the file actually asserts anything about that
        # person; tier-3 `tiers.tier3_merge` verifies and writes an affirmed
        # claim. The rest of the file is processed exactly as any other raw
        # file — no more single-entity claiming.
        # Issue athenaeum#1684: a `.jsonl` shaped as structured machine records
        # (the contact-sync `semantic.jsonl` shape that polluted 950 person
        # pages) is excluded from person hinting ENTIRELY, before
        # `match_person_mentions` ever scans its content — see
        # `athenaeum.intake.is_structured_jsonl_raw_file`'s docstring for the
        # exact shape test and its conservative failure defaults.
        # Issue athenaeum#1716 (moved, athenaeum#1866): `match_person_mentions`
        # can resolve one raw file against many person pages at once (e.g. a
        # memo naming a whole team). Two independent caps now apply, at two
        # different points in the pipeline, deliberately not conflated: this
        # block caps how many hits become CANDIDATES in the tier-2 prompt
        # (`PERSON_HINT_MAX_CANDIDATES`, larger — a candidate is cheap, just a
        # few hundred prompt tokens on a call already made); the action-building
        # step near the end of this function caps how many hint-derived ACTIONS
        # actually get built from the classifier's response
        # (`PERSON_OBSERVATION_MAX_FANOUT`, the pre-existing, narrower cap —
        # see that constant's docstring in `athenaeum.intake`). Both log
        # anything over their cap rather than dropping it silently.
        # Issue athenaeum#2653: the candidate list (literal registry hits plus
        # the owner's reserved slot) is built by ONE helper shared with the
        # batch transport -- see athenaeum.person_hints.build_person_hints.
        hint_set = build_person_hints(
            raw, _wres.store, index, person_registry, config, location=_wres.location
        )
        person_hints = hint_set.candidates
        hint_uids = hint_set.uids

        # --- Tier 1: Programmatic matching ---
        # Issue athenaeum#662: pass config so junk-name matches (here/get/main/reach/lane a
        # and operator-tuned stopwords) are filtered before they cost a tier-3 call.
        matched = tier1_programmatic_match(raw, index, config=config)
        # Issue athenaeum#1866: a uid this file's tier-0 person-registry consult
        # already turned into a hint candidate must not ALSO become a tier1
        # match — matched_names below feeds the "already matched (skip these)"
        # list tier 2 sees, and the unconditional `raw.content[:2000]` update
        # tier1 hits build near the end of this function. Both would bypass the
        # classify-then-verify path this issue exists to enforce. Dropped
        # BEFORE `matched_names` is built (not filtered out later) so neither
        # list-mode ever sees the uid.
        if hint_uids:
            _hint_shadowed = [m for m in matched if m[1] in hint_uids]
            matched = [m for m in matched if m[1] not in hint_uids]
            if _hint_shadowed:
                log.info(
                    "  T1 match dropped (issue athenaeum#1866, now a person "
                    "hint instead): %s",
                    [name for name, _uid, _fpath in _hint_shadowed],
                )
        # Issue athenaeum#2690: an owner-only bridge note may only touch the
        # owner's page, so no literal name match may reach another page.
        _owner_only = is_owner_only_raw(raw_meta)
        if _owner_only:
            matched = [m for m in matched if m[1] == hint_set.owner_uid]
        matched_names = [name for name, _, _ in matched]
        # Issue athenaeum#1184: the fan-out driver — how many existing entities this
        # ONE file's index-key hits dispatched a merge decision for. Recorded on
        # the result (not a separate return value) so every existing caller of
        # ``process_one`` keeps working unchanged.
        result.matched = len(matched)

        for name, uid_or_name, fpath in matched:
            log.info("  T1 match: %s → %s", name, fpath.name)

        if dry_run:
            log.info(
                "  [DRY RUN] T1 matched %d, skipped %d — LLM tiers skipped",
                len(matched),
                len(result.skipped),
            )
            if guard is None or not guard.restricted:
                log.info(
                    "  [DRY RUN] Raw content preview: %s",
                    raw.content[:120].replace("\n", " "),
                )
            return result

        hold = hold_before_model(
            raw,
            [uid for _name, uid, _path in matched],
            index,
            config,
            apart=kept_apart(guard),
        )
        if hold is not None:
            return _keep(result, raw, hold)

        # Deterministic self-resolving-document guard (issue athenaeum#300 follow-up,
        # athenaeum#304): flag embedded self-confirmation claims BEFORE any LLM stage
        # sees the text, so the untrusted-data boundary doesn't depend on the
        # model choosing to notice the claim itself. Mutates only this
        # in-memory RawFile's cached content, not the raw file on disk, so
        # each future run re-reads the real, unflagged raw file — but the
        # flagged text DOES persist downstream into this run's wiki writes
        # (Tier 2's own observations, and the raw.content[:2000] fallback
        # below), by design: the warning is meant to survive into whatever
        # Tier 3 sees, not just the classify prompt.
        raw._content = flag_self_resolving_claims(raw.content)

        # --- Tier 2: Classification ---
        # athenaeum#472: thread a stats object so a response that drops all entities on
        # unparseable JSON (even after the repair pass + one retry) is counted and
        # surfaced in the run summary instead of vanishing into a warning log.
        t2_stats = Tier2ParseStats()
        assert client is not None, "client required for non-dry-run"
        _fill_before = getattr(index.name_vectors, "fill_seconds", 0.0)
        if before_classify is not None:
            before_classify()
        classified = tier2_classify(
            raw,
            matched_names,
            valid_types,
            valid_tags,
            valid_access,
            client,
            store=_wres.store,
            location=_wres.location,
            usage=usage,
            config=config,
            stats=t2_stats,
            person_candidates=person_hints or None,
            relevance_policy=relevance_policy,
        )
        result.degraded += t2_stats.degraded
        result.truncated += t2_stats.truncated  # issue athenaeum#476
        late_left: dict[str, list[tuple[int, str]]] = {}
        if hint_set.candidates and not (t2_stats.degraded or t2_stats.truncated):
            # athenaeum#4303: the classifier read only the start of a long note.
            late_stats = Tier2ParseStats()
            late, late_left = late_person_claims(
                raw,
                hint_set.candidates,
                person_aliases(person_registry, hint_set.uids),
                matched_names,
                valid_types,
                valid_tags,
                valid_access,
                client,
                store=_wres.store,
                location=_wres.location,
                usage=usage,
                config=config,
                stats=late_stats,
                relevance_policy=relevance_policy,
            )
            classified = join_claims(classified, late)
            result.degraded += late_stats.degraded
            result.truncated += late_stats.truncated
            t2_stats.degraded += late_stats.degraded
            t2_stats.truncated += late_stats.truncated
            t2_stats.unwritten.extend(late_stats.unwritten)
            t2_stats.hint_drops.update(late_stats.hint_drops)
        if t2_stats.degraded or t2_stats.truncated:
            # athenaeum#4292: what the note said is unknown, so it is kept. The
            # failure count and back-off bound how often it is paid for again.
            raise UnreadableClassificationError(t2_stats.degraded, t2_stats.truncated)
        log.info("  T2 classified %d new entities", len(classified))
        if _owner_only:
            # Issue athenaeum#2690: deterministic owner-only scope, before tier 3.
            classified = restrict_to_owner(classified, hint_set.owner_uid, raw.ref)
        # Issue athenaeum#1866: one decision per hinted candidate, defaulting to
        # "the classifier never asserted anything about this person" — every
        # branch below (a dropped item, a fan-out-capped action, a write-merge
        # verdict) OVERWRITES this default; a candidate that never appears in
        # any of them genuinely was not asserted.
        hint_decisions = {uid: ("classify", "not_asserted") for uid in hint_uids}
        for _uid, _reason in t2_stats.hint_drops.items():
            hint_decisions[_uid] = ("classify", _reason)

        # Enforce the sticky intake access (issue athenaeum#320 §5) on every NEW entity the
        # LLM created from this raw: the screener's label is authoritative and is
        # never downgraded. Scoped to new entities only; a merge into a pre-existing
        # page (below) does not relabel that page from this one raw file.
        keep_note_access(classified, sticky_access)
        do_not_log(private_names := private_pages(classified, config), only=True)
        hiding = without_public_companies(
            private_names, store, config, index, location=_wres.location
        )

        # Issue athenaeum#680: a candidate whose name is a filename/path (a code artifact)
        # must NOT become a wiki entity — the repo is the source of truth for its own
        # code, so a memory of it is stale by construction and costs a session to
        # disprove. Drop it AT CREATION, before the tier-3 create call (complementary
        # to, and no change to, athenaeum#662's read-side stopword gate).
        classified, _dropped_code = partition_code_artifact_classifications(
            classified, config
        )
        for _name in _dropped_code:
            log.info(
                "  T3 create skipped (issue athenaeum#680, code artifact): %s", shown_name(_name)
            )

        # Issue athenaeum#1126: a candidate whose name is a bare email address must
        # not become a NEW entity named after that address — resolve it to the
        # entity that owns the address (via the sanctioned recall reverse lookup)
        # or decline it loudly rather than mint an orphan address-named page.
        # excluded_index is the run's shared ExcludedRecordIndex
        # (athenaeum#883, athenaeum#1124) so the O(corpus) contacts scan is paid
        # once, not per address. entity_index=index (athenaeum#2180) is this
        # run's own EntityIndex — already kept coherent with every create via
        # `index.register()` below and already threaded to the sibling
        # pii_attribution calls in this same scope — so a candidate's
        # uid->page lookup reuses it instead of a fresh full scan per
        # candidate. See docs/design/librarian-email-gate-index-coherence.md.
        address_outcome = resolve_address_named_classifications(
            classified,
            store=_wres.store,
            location=_wres.location,
            config=config,
            excluded_index=excluded_index,
            entity_index=index,
            look_up=rights_of(raw).may_read(),
        )
        classified = address_outcome.kept
        # athenaeum#4490: an address from a stricter note is not logged.
        _private = guard is not None and guard.restricted
        for _address, _uid, _display_name in address_outcome.resolved:
            log.info(
                "%s: address=%s uid=%s name=%r",
                TIER2_ADDRESS_RESOLVED_MARKER,
                WITHHELD if _private else without_addresses(_address),
                _uid,
                WITHHELD if _private else _display_name,
            )
        address_escalations = address_questions(
            address_outcome.declined, raw, look_up=rights_of(raw).may_read()
        )
        for _ref_name, _reason in address_outcome.declined:
            log.warning(
                "%s: ref=%s address=%s reason=%s",
                TIER2_ADDRESS_UNRESOLVED_MARKER,
                raw.ref,
                WITHHELD if _private else without_addresses(_ref_name),
                _reason,
            )

        # Issue athenaeum#1173: create-path name gate. Sits immediately after the
        # athenaeum#1126 address gate above (same "kept" chaining) and BEFORE
        # actions are built — a rejected/escalated name never reaches a tier-3
        # create action. See gate_create_name_classifications' docstring.
        # Issue athenaeum#1170: `index` (already a local parameter here) is threaded
        # through so a colliding create disambiguates against — or escalates
        # for — the existing page instead of minting a duplicate.
        # Issue athenaeum#1615: thread the same tier-2 client through so a missed
        # exact-name lookup falls back to the meaning-based (embedding + tier-2
        # confirmation) resolver instead of creating unconditionally.
        # Issue athenaeum#1657: thread this raw file's own tier-1 matches so a
        # create whose name is a name-structure variant of one of them reaches
        # the fold/mint model decision instead of minting unconditionally.
        name_gate_outcome = gate_create_name_classifications(
            classified,
            raw.ref,
            raw.content,
            config,
            index=index,
            client=client,
            usage=usage,
            tier1_matched_entities=matched,
            variant_candidate_builder=collect_create_name_variant_candidates,
        )
        classified = name_gate_outcome.kept
        address_escalations.extend(name_gate_outcome.escalations)
        # athenaeum#4190: embedding the page names is work for every file, so it
        # is left out of this file's own time limit.
        if started_at_file is not None:
            started_at_file += (
                getattr(index.name_vectors, "fill_seconds", 0.0) - _fill_before
            )

        # Issue athenaeum#2647: the relevance policy's post-classify gate -- the
        # SAME ``gate_classified_entities`` call sits in
        # ``batch.process_batch_run``. A confident ``never`` match is dropped;
        # an unsure one escalates to the reasoning tier and, if that is
        # unsure too, is dropped (never held). ``None``/empty policy: no-op.
        _rel_jsonl = raw.path.suffix.lower() == ".jsonl"
        if (relevance_policy is not None and relevance_policy.rules) or _discarded_types:
            _rel_outcome = gate_classified_entities(
                classified,
                relevance_policy,
                raw_ref=raw.ref,
                raw_content=raw.content,
                jsonl=_rel_jsonl,
                client=client,
                usage=usage,
                config=config,
                discarded=_discarded_types,
            )
            classified = _rel_outcome.kept
            result.relevance_drops.extend(_rel_outcome.drops)
            for _rd in _rel_outcome.drops:
                if _rd.existing_uid in hint_decisions:
                    hint_decisions[_rd.existing_uid] = ("classify", "dropped")

        # Build actions
        actions = []
        # Issue athenaeum#1866: hint-derived actions (a candidate the tier-2
        # classifier affirmed a claim for) are capped SEPARATELY from ordinary
        # classify/tier1 actions, at the pre-existing, narrower
        # `PERSON_OBSERVATION_MAX_FANOUT` — see that constant's docstring in
        # `athenaeum.intake` for why this cap moved here rather than being
        # removed.
        # Issue athenaeum#2653: the owner's claim is exempt from that cap.
        _claimed = list(classified)
        classified, _capped_uids = cap_hint_claims(
            classified, hint_set.owner_uid, raw.ref, cap=hint_claim_cap(raw.content)
        )
        address_escalations.extend(capped_claim_escalations(_claimed, classified, raw.ref))
        for name, text, why in t2_stats.unwritten:
            if progress_of(raw, _wres.store, _wres.location).has_text_about(name, index):
                log.info("  Not asked about: %s (%s)", ALREADY_WRITTEN, raw.ref)
                result.relevance_drops.append(CategoryDrop(ALREADY_WRITTEN, ""))
                result.handled_no_op = True
                continue
            address_escalations.append(
                unwritten_claim_escalation(name, raw.ref, why, text.strip() or raw.content)
            )
        for _capped_uid in _capped_uids:
            hint_decisions[_capped_uid] = ("classify", "dropped")
        for c in classified:
            if c.from_person_hint:
                actions.append(build_hint_action(c))
                continue
            actions.append(
                EntityAction(
                    kind="create" if c.is_new else "update",
                    name=c.name,
                    entity_type=c.entity_type if c.is_new else "",
                    tags=c.tags if c.is_new else [],
                    access=c.access if c.is_new else "",
                    existing_uid=c.existing_uid,
                    cut_from_name=c.cut_from_name,
                    new_uid=c.new_uid,
                    observations=c.observations or note_start(raw.content, c.name, config),
                )
            )

        # Every match is an update, a page with no uid included: one that cannot
        # be told apart is escalated, never dropped (athenaeum#4282).
        left_out: dict[str, list[tuple[int, str]]] = {}
        _firsts = first_names(matched, index)
        for name, uid_or_name, _fpath in matched:
            excerpt, left_out[name] = note_excerpt(
                raw.content, name, first_name=_firsts.get(name, "")
            )
            actions.append(
                EntityAction(
                    kind="update",
                    name=name,
                    entity_type="",
                    tags=[],
                    access="",
                    existing_uid=uid_or_name,
                    observations=excerpt,
                )
            )

        if not _owner_only:
            actions.extend(past_cap_updates(actions, hint_set.past_cap))
        follow_folds(actions, index)
        mark_namesakes(actions, raw.content, index, person_registry)

        # Issue athenaeum#2647: a fact landing on an EXISTING page is judged by
        # that page's own type/tags/uid -- the Tier-3 relevance gate, shared
        # with ``batch.process_batch_run`` and run before any Tier-3 call.
        if (relevance_policy is not None and relevance_policy.rules) or _discarded_types:
            actions, _rel_update_drops = gate_update_actions(
                actions,
                relevance_policy,
                index=index,
                raw_content=raw.content,
                jsonl=_rel_jsonl,
                raw_ref=raw.ref,
                discarded=_discarded_types,
            )
            result.relevance_drops.extend(_rel_update_drops)
            for _rd in _rel_update_drops:
                if _rd.existing_uid in hint_decisions:
                    hint_decisions[_rd.existing_uid] = ("classify", "dropped")

        # athenaeum#4307: after the relevance gate, so what it drops is not asked about.
        actions, unchecked = hold_past_cap(
            actions,
            raw.content,
            hint_set.past_cap,
            person_aliases(
                person_registry, [*hint_set.uids, *(uid for uid, _name in hint_set.past_cap)]
            ),
            [c["name"] for c in hint_set.candidates],
        )
        # athenaeum#4308: not for a note that is dropped, or kept to one page, on purpose.
        unread = (
            []
            if _owner_only or is_structured_jsonl_raw_file(raw)
            else unread_passages(raw.content, config)
        )
        address_escalations.extend(
            left_out_escalations(
                actions,
                left_out,
                raw.ref,
                late_left,
                unchecked,
                unread,
                withhold_unread=access_is_stricter_than_default(raw.content),
            )
        )

        hold = hold_after_model(
            raw,
            actions,
            asked_openly(guard, address_escalations),
            hiding,
            index,
            config,
            apart=kept_apart(guard),
        )
        if hold is not None:
            return _keep(result, raw, hold)

        if not actions:
            log.info("  No actions needed for %s", raw.ref)
            # Issue athenaeum#1866: no hint-derived action was built at all (every
            # hinted candidate is either unasserted or was dropped at classify
            # time), so `hint_decisions` is already final — no write-merge stage
            # runs on this early-return path.
            result.person_hint_decisions = sorted(
                (uid, tier, verdict) for uid, (tier, verdict) in hint_decisions.items()
            )
            if (
                address_escalations
                or incoming_handles
                or correspondent_from_raw(raw).address
            ):
                # Issue athenaeum#1126: the raw file is unlinked after this run
                # regardless of outcome (below, on the write path) — if the ONLY
                # classification for this file was a declined address, the
                # early return above would otherwise destroy the fact silently.
                # Flush the escalation(s) through the same write/escalate seam
                # the normal completion path uses.
                #
                # Issue athenaeum#1109: also reached (with `address_escalations` possibly
                # empty) when this raw carries populated source handles but Tier
                # 1/2 found NO action to take for it at all — the most direct
                # form of "these handles are about to be silently dropped".
                # `_apply_tier3_results` raises before this would otherwise be a
                # silent no-op return.
                _apply_tier3_results(
                    result,
                    new_entities=[],
                    pending_updates=[],
                    updated_uids=[],
                    escalations=address_escalations,
                    store=store,
                    wiki_location=wiki_location,
                    index=index,
                    config=config,
                    incoming_handles=incoming_handles,
                    raw=raw,
                    excluded_index=excluded_index,
                    guard=guard,
                    private_names=hiding,
                )
            return result

    # athenaeum#4490: a page the note may not join gets a pointer here, and the note is
    # not sent to the merge model for it.
    if guard is not None:
        made = len(actions)
        actions, kept_off = keep_off_pages(guard, actions, index, raw)
        result.updated.extend(kept_off)
        if len(actions) < made:
            incoming_handles = {}  # the handles are on the note's card, with the note

    # --- Tier 3: LLM-call phase (issue athenaeum#898: writes NOTHING yet) ---
    # Issue athenaeum#994: the per-file LLM-call / wall-clock bound is now
    # checked INCREMENTALLY, inside tier3_derive_actions itself, after each
    # entity action — not once here, after the whole file's actions have
    # all already run. A trip raises RawFileOverBudgetError carrying
    # whatever completed before the bound tripped (see that exception's
    # docstring); caught below, that partial progress is written durably
    # before re-raising, rather than discarded.
    assert effective_write_client is not None, "write client required for non-dry-run"
    # Issue athenaeum#1866: snapshot BEFORE the call — `usage.person_hint_decisions`
    # is a run-wide accumulator (mirrors `usage.api_calls`'s own
    # `calls_before_file` snapshot immediately below), not per-file, so only
    # entries appended from THIS index onward belong to this file's hints.
    _hint_decisions_before = len(usage.person_hint_decisions) if usage is not None else 0
    # Issue athenaeum#2216: one AttributionContext per raw file, reusing the
    # EntityIndex/ExcludedRecordIndex this call already has in hand (no
    # second O(corpus) scan) — the same sharing build_attribution_context's
    # own docstring documents. Without this, a plain synchronous run never
    # reaches the prose-compile scrub at all, since tier3_derive_actions
    # (and tier3_create/tier3_merge below it) only scrub when given a real
    # context.
    step = phase_clock()
    attribution_context = pii_attribution.build_attribution_context(
        store,
        config,
        excluded_index=excluded_index,
        entity_index=index,
    )
    attribution_context = replace(attribution_context, writer=rights_of(raw))
    log_slow_step("entity/attribution-context", step)
    try:
        new_entities, pending_updates, updated_uids, escalations = tier3_derive_actions(
            raw,
            actions,
            index,
            _wres.store,
            effective_write_client,
            location=_wres.location,
            usage=usage,
            config=config,
            attribution_context=attribution_context,
            max_api_calls_for_file=max_api_calls_for_file,
            max_runtime_for_file=max_runtime_for_file,
            calls_before_file=calls_before_file,
            started_at_file=started_at_file,
            audit_hook=audit_hook,
        )
    except ValueError:
        # Its message may quote the page (athenaeum#3174).
        if not private_names:
            raise
        return _keep(result, raw, PAGE_FAILED)
    except RawFileOverBudgetError as exc:
        # Issue athenaeum#994: land the partial progress BEFORE propagating
        # the error, so the entity loop's over-bound handling (which never
        # unlinks the raw file and records a quarantine-ledger violation,
        # unchanged from athenaeum#898) sits on top of durable partial work
        # instead of discarding it. Mirrors the full-completion write path
        # below exactly, applied to the exception's partial payload instead
        # of a clean return.
        #
        # Issue athenaeum#1109: `incoming_handles` is deliberately NOT passed here
        # (left at its default, `None`). This is athenaeum#994's partial-progress
        # path — the whole point is that already-computed work lands durably
        # no matter what. Refusing this write over a handle-placement miss
        # would risk losing legitimate partial progress the budget trip cut
        # short before it got there. The over-budget/quarantine-ledger path
        # (unchanged) still flags this file, so it is retried next run.
        _apply_tier3_results(
            result,
            new_entities=exc.new_entities,
            pending_updates=exc.pending_updates,
            updated_uids=exc.updated_uids,
            escalations=address_escalations + exc.escalations,
            store=store,
            wiki_location=wiki_location,
            index=index,
            config=config,
            raw=raw,
            excluded_index=excluded_index,
            guard=guard,
            private_names=hiding,
        )
        raise

    # Issue athenaeum#1866: fold in the write-merge stage's own verdicts —
    # `tiers.tier3_merge`/`tiers.parse_merge_ops_response` append directly
    # to `usage.person_hint_decisions` for every hint-derived action this
    # file's tier3_derive_actions call just ran, mirroring the
    # `citation_only_merges`/`full_merges` out-param convention. These
    # OVERWRITE the "classify" default recorded above — a candidate that
    # reached write-merge has a more specific, final verdict than
    # "not_asserted".
    if usage is not None:
        for _uid, _tier, _verdict in usage.person_hint_decisions[_hint_decisions_before:]:
            if _uid in hint_decisions:
                hint_decisions[_uid] = (_tier, _verdict)
    result.person_hint_decisions = sorted(
        (uid, tier, verdict) for uid, (tier, verdict) in hint_decisions.items()
    )

    # All LLM calls succeeded AND this file is within its per-file budget.
    _apply_tier3_results(
        result,
        new_entities=new_entities,
        pending_updates=pending_updates,
        updated_uids=updated_uids,
        escalations=address_escalations + escalations,
        store=store,
        wiki_location=wiki_location,
        index=index,
        config=config,
        incoming_handles=incoming_handles,
        raw=raw,
        excluded_index=excluded_index,
        guard=guard,
        private_names=hiding,
    )
    return result
