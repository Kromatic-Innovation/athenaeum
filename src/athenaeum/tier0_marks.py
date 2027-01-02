# SPDX-License-Identifier: Apache-2.0
"""The Tier 0 steps that mark an existing page, and the correspondent contact record.

:func:`tier0_marks` runs the deterministic steps after the structured upsert, in order:
source handles, hard bounce, bounce verdict, do-not-email. None of them calls a model.
:func:`record_correspondent_contact` runs later, when a compile has just created a person
page: it records the address the raw file came from on the contacts surface.

:mod:`athenaeum.librarian` calls both and is never imported here (athenaeum#3348).

Layering: tier 6 routine.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from athenaeum import pii_attribution
from athenaeum import storage as _storage
from athenaeum.bounce_contract import (
    check_tier0_bounce_conformance,
    check_tier0_bounce_verdict_conformance,
)
from athenaeum.bounce_join import WIKI_BOUNCED_FIELD
from athenaeum.compile_io import (
    path_exists,
    read_text,
    require_given,
    resolved_path,
    write_page_text,
)
from athenaeum.compile_routing import (
    CorrespondentRef,
    correspondent_from_raw,
    resolve_correspondent_page,
)
from athenaeum.contact_patterns import HardBounceFact, find_hard_bounce_code
from athenaeum.intake import Tier0Outcome
from athenaeum.intake_destination import (
    destination_for_new_entity,
    page_is_private,
    private_place_of_page,
)
from athenaeum.models import (
    EntityIndex,
    EscalationItem,
    ProcessingResult,
    RawFile,
    WikiEntity,
    parse_frontmatter,
    render_frontmatter,
)
from athenaeum.note_progress import progress_of
from athenaeum.note_rights import NOT_LOOKED_UP, rights_of
from athenaeum.page_names import page_uid
from athenaeum.person_registry import PERSON_TYPE, PersonRegistry
from athenaeum.pii import (
    OBSERVED_CONTACT_OTHER_ENTITY,
    OBSERVED_CONTACT_RECORD_WITHOUT_UID,
    OBSERVED_CONTACT_UNREADABLE,
    PII_ENTITY_CLASS,
    DoNotEmailRequest,
    ExcludedRecordIndex,
    find_do_not_email_request,
    find_inline_emails,
    mark_bounced,
    mask_contact_address,
    record_observed_contact_value,
)
from athenaeum.questions_aside import without_names
from athenaeum.registry import collect_handles
from athenaeum.schemas import validate_wiki_meta
from athenaeum.storage import (
    MISSING,
    DiscardedPlacement,
    PageLocator,
    ReadOnlySurfaceError,
    note_discard,
    off_page_fields,
    require_writable_path,
    root_arg,
)
from athenaeum.strict_notes import declared_location
from athenaeum.stricter_note import WITHHELD, NoteGuard, guard_for

log = logging.getLogger(__name__)


def _pinned(
    meta: dict[str, Any],
    has_page: Callable[[str], bool],
    store: _storage.StorageFacade | None,
    config: dict[str, object] | None,
    location: str | None,
) -> str:
    """The uid of the page the note with *meta* names, ``""`` when it names none."""
    uid = str(meta.get("uid", "") or "").strip()
    if store is None or store is MISSING:
        return uid
    return page_uid(
        uid,
        has_page,
        store=store,
        config=config,
        location=location,
    )


def tier0_handle_upsert(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade = MISSING,
    valid_types: list[str] = MISSING,
    dry_run: bool = False,
    *,
    person_registry: "PersonRegistry | None" = None,
    config: dict[str, object] | None = None,
    location: str | None = None,
) -> tuple[WikiEntity, bool] | None:
    """Deterministically merge a pre-structured seed's source-handle keys onto
    an EXISTING entity page, LLM-free (issue athenaeum#486).

    *person_registry* (issue athenaeum#1183, keyword-only, ``None`` default):
    when supplied AND the seed declares ``type: person``, entity resolution
    below (both the uid-declared and the name/alias-fallback branch) resolves
    against :class:`~athenaeum.person_registry.PersonRegistry` instead of
    *index* — a person page is demoted out of *index*'s name/alias keys by
    athenaeum#1183 (see :data:`athenaeum.models.DEMOTED_NAME_MATCH_TYPES`), so
    ``index.lookup(name)`` can no longer find one. The merge/write mechanics
    below this resolution step are UNCHANGED either way: they operate on
    whatever ``existing_path`` was resolved to, on disk, exactly as before.
    ``None`` (every pre-athenaeum#1183 caller) leaves a ``type: person`` seed on
    the original *index*-resolved path, byte-for-byte unchanged.

    athenaeum#454 seeds source handles (athenaeum#453's schema) by writing raw intake that carries
    ``uid``/``type``/``name`` plus the source-handle frontmatter keys. When the
    entity is NEW, :func:`~athenaeum.intake.tier0_passthrough` promotes it verbatim and the handles
    land as frontmatter. When it already EXISTS, tier0 declines (uid in index,
    the idempotency gate) and — before this path existed — the raw fell through
    to the Tier 2/3 LLM tiers, which classify the handle block as prose and fold
    it into the page body. The structured ``source_handles`` schema (athenaeum#453) was
    lost, so ``registry.json`` could not resolve the seeded entity and athenaeum#454's
    "seed via raw intake, no hand-edit" acceptance was unreachable.

    This path applies the seed's populated source-handle keys directly onto the
    existing page's frontmatter, verbatim — never through the LLM — so a re-seed
    onto a known entity lands as frontmatter, exactly like a first seed does
    through tier0 passthrough.

    Entity resolution (issue athenaeum#692): a seed rarely knows the wiki's internal
    ``uid`` — an agent or athenaeum#454 source-handle seed names the company but supplies
    only ``type``/``name`` plus the handle keys. When the raw declares a ``uid``
    it is used directly (the athenaeum#486 path); when it does not, the EXISTING entity is
    resolved deterministically by name/alias via the index, and the handles are
    upserted onto that page. Before athenaeum#692 the uid-less shape fell through to the
    LLM tiers, which flattened the handle block into the page body as prose and
    lost the athenaeum#453 schema — the bug this closes.

    Eligibility (ALL required, else return ``None`` so the caller falls through
    to Tier 1/2/3 with today's behaviour intact): frontmatter parses;
    ``type``/``name`` are non-empty; ``type`` is in the allowlist; the raw
    carries at least one *populated* source handle; and the entity ALREADY
    exists — resolved by ``uid`` when the raw declares one, otherwise by
    name/alias (matching an entity-format page of the same ``type``). A
    pre-structured raw that carries no source handle (an ordinary note re-intake)
    is left to the LLM tiers untouched. A handle seed that resolves to no
    existing entity (or a cross-type / non-entity page) is logged at WARNING and
    declined — it fails loudly rather than silently degrading to body prose.

    Idempotent (AC #4 — "re-running the same seed is a no-op"): the write is
    gated on an actual source-handle delta. When the seed introduces no new or
    changed handle value, the page is left byte-for-byte unchanged and this
    returns ``(entity, False)`` — no rewrite, no ``updated`` bump. When a handle
    is added or changed, the page is rewritten with the merged frontmatter (and
    ``updated`` stamped to today) and ``(entity, True)`` is returned.
    """
    require_given("tier0_handle_upsert", valid_types=valid_types)
    meta, _ = parse_frontmatter(raw.content)
    if not meta:
        return None
    etype = str(meta.get("type", "") or "").strip()
    name = str(meta.get("name", "") or "").strip()
    # type + name are always required; uid is resolved by name below when the
    # seed does not self-declare one (issue athenaeum#692).
    if not etype or not name:
        return None
    if etype not in valid_types:
        return None

    incoming = collect_handles(meta)
    if not incoming:
        # Not a handle seed — leave it to the LLM tiers unchanged.
        return None

    target_registry = person_registry if etype == PERSON_TYPE else None
    uid = _pinned(
        meta,
        lambda wanted: (
            target_registry.get_by_uid(wanted) is not None
            if target_registry is not None
            else index.get_by_uid(wanted) is not None
        ),
        store,
        config,
        location,
    )

    guard = None
    if store is not MISSING:
        guard = guard_for(
            raw,
            store,
            config,
            root=root_arg(store, "knowledge_root"),
            location=location,
        )

    if uid:
        if target_registry is not None:
            _entry = target_registry.get_by_uid(uid)
            existing_path = _entry.path if _entry is not None else None
        else:
            existing_path = index.get_by_uid(uid)
        if existing_path is None or not path_exists(existing_path):
            # New entity — tier0_passthrough owns it; nothing to upsert onto.
            return None
    else:
        # athenaeum#692: a source-handle seed that carries the handle frontmatter +
        # ``type``/``name`` but NO internal ``uid`` (the normal shape — an agent
        # or seed naming a company does not know its wiki uid). Before this, such
        # a raw fell through to the LLM tiers and its handle block was flattened
        # into the page BODY as prose, silently losing the athenaeum#453 schema. Resolve
        # the EXISTING entity deterministically by name/alias and upsert onto it,
        # exactly as the uid-bearing path does.
        if target_registry is not None:
            registry_resolved = target_registry.lookup(name)
            if registry_resolved is None or not registry_resolved.uid:
                log.warning(
                    "  T0 handle-upsert: seed for %r (%s) carries source handles "
                    "%s but names no existing person-registry entry and declares "
                    "no uid — not placed as frontmatter; fix the seed's name/uid",
                    name,
                    etype,
                    sorted(incoming),
                )
                return None
            uid, existing_path = registry_resolved.uid, registry_resolved.path
            if not path_exists(existing_path):
                log.warning(
                    "  T0 handle-upsert: seed for %r (%s) matched person-registry "
                    "entry %s, but that page no longer exists on disk — source "
                    "handles %s not placed",
                    name,
                    etype,
                    existing_path.name,
                    sorted(incoming),
                )
                return None
        else:
            resolved = index.lookup(name)
            if resolved is None:
                # Names no existing entity — this deterministic path only UPSERTS
                # onto an existing page (creating a new entity is tier0_passthrough's
                # job, which requires a uid). Fail LOUDLY rather than let the handle
                # block degrade to prose downstream (the actual athenaeum#692 defect).
                log.warning(
                    "  T0 handle-upsert: seed for %r (%s) carries source handles "
                    "%s but names no existing entity and declares no uid — not "
                    "placed as frontmatter; fix the seed's name/uid",
                    name,
                    etype,
                    sorted(incoming),
                )
                return None
            resolved_uid, existing_path = resolved.uid, resolved.path
            if (
                not resolved_uid
                or not path_exists(existing_path)
                or not index.has_entity_format(existing_path)
            ):
                # Matched a name-only (non-entity-format) page — no uid to key on and
                # not a source-handle target. Surface it, then leave it unchanged.
                log.warning(
                    "  T0 handle-upsert: seed for %r (%s) matched a non-entity page "
                    "%s — source handles %s not placed; fix the seed's name/uid",
                    name,
                    etype,
                    existing_path.name,
                    sorted(incoming),
                )
                return None
            uid = resolved_uid

    existing_meta, existing_body = parse_frontmatter(
        read_text(existing_path)
    )
    if not existing_meta:
        return None

    # Guard against a cross-type upsert: a name can resolve to a same-named
    # entity of a different type. Only upsert when the existing page's type
    # matches the seed's declared type (a uid-bearing seed is trusted as before).
    existing_type = str(existing_meta.get("type", "") or "").strip()
    if existing_type and existing_type != etype:
        log.warning(
            "  T0 handle-upsert: seed for %r declares type %s but the matched "
            "page %s is type %s — source handles not placed",
            name,
            etype,
            existing_path.name,
            existing_type,
        )
        return None

    # Merge the seed's populated handle keys onto the existing frontmatter, in
    # cleaned/canonical form (so the compiled page matches athenaeum#453's schema and the
    # registry resolves it). Only keys the seed actually populates are touched.
    existing_handles = collect_handles(existing_meta)
    changed = any(existing_handles.get(key) != value for key, value in incoming.items())

    merged_meta = dict(existing_meta)
    for key, value in incoming.items():
        merged_meta[key] = value

    existing_aliases = existing_meta.get("aliases")
    existing_tags = existing_meta.get("tags")
    entity = WikiEntity(
        uid=uid,
        type=etype,
        name=name,
        aliases=[
            str(a)
            for a in (existing_aliases if isinstance(existing_aliases, list) else [])
            if a
        ],
        access=str(existing_meta.get("access", "internal")),
        tags=[
            str(t)
            for t in (existing_tags if isinstance(existing_tags, list) else [])
            if t
        ],
        created=str(existing_meta.get("created", date.today().isoformat())),
        updated=str(existing_meta.get("updated", date.today().isoformat())),
        body=existing_body,
    )

    if not changed:
        # True no-op: the handles already match. Do not rewrite (byte-for-byte
        # stable across re-seeds), do not bump ``updated``.
        return entity, False

    updated_today = date.today().isoformat()
    merged_meta["updated"] = updated_today
    entity.updated = updated_today

    # Schema-gate the merged frontmatter before write — same guarantee tier0
    # passthrough gives. Source-handle keys ride through via extra="allow".
    validate_wiki_meta(merged_meta, declared_types=valid_types, off_page=off_page_fields(config))

    if dry_run:
        return entity, True

    # Issue athenaeum#2621: a page on a read-only mount is never rewritten.
    # Raises ReadOnlySurfaceError; ``process_one`` turns that into a retained
    # raw (never the "handled, delete it" no-op outcome).
    require_writable_path(
        existing_path, root_arg(store, "knowledge_root"), config, op="tier-0 page update"
    )

    if guard is not None and not guard.accepts(read_text(existing_path)):
        guard.keep_off(existing_path, index=index)  # athenaeum#4490
        return entity, True

    write_page_text(
        existing_path,
        render_frontmatter(merged_meta) + "\n" + existing_body,
    )
    return entity, True


def tier0_bounce_mark(
    raw: RawFile,
    store: _storage.StorageFacade = MISSING,
    config: dict[str, object] | None = None,
    dry_run: bool = False,
    excluded_index: ExcludedRecordIndex | None = None,
    *,
    location: str | None = None,
) -> HardBounceFact | None:
    """Deterministically recognize + mark a hard-bounce fact, LLM-free (issue athenaeum#765).

    A hard-bounce fact arrives as an ORDINARY free-text raw-intake note — the
    same ``remember()`` call every other fact uses. No new intake schema, no
    ``type:`` field, no dedicated code path: this is just one more
    decline-or-apply branch in the SAME tier dispatch every raw file already
    goes through in :func:`~athenaeum.compile_file.process_one`, mirroring
    :func:`tier0_handle_upsert`'s shape (deterministic, eligibility-gated, ``None`` falls through to
    Tier 1/2/3 with today's behaviour intact).

    Eligibility (ALL required, else ``None``):

    - the raw's OWN frontmatter carries a non-empty ``observed_at`` and
      ``source`` — both PRE-EXISTING generic per-claim fields (athenaeum#424,
      athenaeum#90) every ``remember()`` call can already carry, not a new
      schema; and
    - the body text is recognized by :func:`athenaeum.contact_patterns.detect_hard_bounce_fact`
      — exactly one email-shaped identifier plus a ``5.x.x`` hard-bounce
      diagnostic. A ``4.x`` (transient) diagnostic, or a note naming zero or
      several addresses, never matches and is left for the LLM tiers.

    On a match, the mark is written to the identifier's contact record on
    the PII/contacts surface (:func:`athenaeum.pii.mark_bounced`) unless
    *dry_run*, mirroring :func:`tier0_handle_upsert`'s dry-run posture
    (detect and report, never write).

    The eligibility decision itself lives in
    :func:`athenaeum.bounce_contract.check_tier0_bounce_conformance`, which
    this function calls and then does nothing but write on top of (issue athenaeum#854).
    That is deliberate: the same decision is published as a read-only
    conformance check a producer can run BEFORE submitting a batch
    (``athenaeum bounce-contract``, ``docs/extending/tier0-bounce-note-contract.md``),
    and sharing one code path is what stops the published contract from
    drifting away from the gate it describes. Behaviour here is unchanged —
    a non-conforming note still falls through to Tier 1/2/3 with no error.

    Args:
        excluded_index: The batch's shared
            :class:`~athenaeum.pii.ExcludedRecordIndex`, threaded straight
            through to :func:`~athenaeum.pii.mark_bounced` (issue athenaeum#883).
            It is built ONCE at the ``ctx.raw_files`` compile-loop level and
            passed DOWN — never built here, which would rebuild it once per
            raw file and defeat the fix entirely. ``None`` (every existing
            caller, and every test calling this directly) keeps today's
            unindexed per-call scan and today's behaviour exactly.
    """
    check = check_tier0_bounce_conformance(raw.content)
    if not check.conforms:
        return None

    # `conforms` is exactly the conjunction the eligibility list above states,
    # so these three are populated together and never None here.
    fact = check.fact
    assert (
        fact is not None and check.observed_at is not None and check.source is not None
    )
    source: str | dict[str, Any] = check.source

    if dry_run:
        return fact

    # A bounce names an address, not an owner: no uid, so no field rule applies. The
    # store says where the contact records of the ``pii`` class are kept.
    contacts_dest = _storage.record_destination(store, config, page_type=PII_ENTITY_CLASS)
    mark_bounced(
        contacts_dest,
        fact.identifier,
        diagnostic=fact.diagnostic,
        observed_at=check.observed_at,
        source=source,
        index=excluded_index,
    )
    return fact


def tier0_bounce_verdict_mark(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade = MISSING,
    dry_run: bool = False,
    *,
    config: dict[str, object] | None = None,
    location: str | None = None,
) -> tuple[WikiEntity, bool] | None:
    """Deterministically stamp a verified-undeliverable, non-RFC bounce
    verdict onto an EXISTING wiki page's ``bounced:`` frontmatter field
    (issue athenaeum#1341 — a narrow, scoped REVERSAL of athenaeum#852's
    read-only stance on that field).

    **Why athenaeum#852's read-only stance is reversed, narrowly.**
    athenaeum#852 decided the wiki ``bounced:`` field
    (:data:`athenaeum.bounce_join.WIKI_BOUNCED_FIELD`) is written by "a
    producer outside athenaeum" and athenaeum only ever reads it, via
    :func:`athenaeum.bounce_join.wiki_bounced_value`, reached from
    :func:`athenaeum.bounce_divergence.compute_divergence`, from the public
    :func:`athenaeum.deliverability_for_page` consumer API
    (:mod:`athenaeum.bounce_join`, issue athenaeum#2470) and via this
    module's own frontmatter reads, below. That held because
    every non-RFC verdict already had SOME producer. It no longer holds for
    one narrow class: voltaire's historical bounce-bio backfill normalizes
    the verifalia verdicts it recognizes into RFC 3463-conforming notes
    (caught by :func:`tier0_bounce_mark` above), but explicitly leaves a bare
    SMTP ``550``/``552`` reply — and any other verified-permanent, non-RFC
    verdict — un-normalized, because "a separate, athenaeum-side structured
    path handles those, not this one." Before this function, that path did
    not exist: such a note fell through Tier 0 entirely and compiled as
    ordinary LLM-reasoned prose, silently losing the structured fact. This
    function is that path — scoped to exactly the verdict class athenaeum#852
    left an actual gap for, nothing broader.

    **WIKI surface only — never PII.** This function takes no
    contacts-root/excluded-surface argument at all (mirroring
    :func:`tier0_do_not_email_mark`'s own hard constraint) and never calls
    :func:`athenaeum.pii.mark_bounced`. :mod:`athenaeum.bounce_join`'s
    ``hard_bounced`` (PII, RFC ``5.x.x`` only) vs. ``wiki_verdict`` (wiki,
    opaque union) separation is exactly what a verified-but-non-RFC verdict
    is supposed to land on — the wiki half — and this function writes
    nothing else. It never promotes a verdict written here into a PII mark;
    nothing in this codebase reads ``bounced:`` back into
    :func:`~athenaeum.pii.mark_bounced` either.

    Eligibility is
    :func:`athenaeum.bounce_contract.check_tier0_bounce_verdict_conformance`,
    which this function calls and then does nothing but write on top of —
    same drift-prevention shape as :func:`tier0_bounce_mark` sharing
    :func:`~athenaeum.bounce_contract.check_tier0_bounce_conformance`. A note
    already carrying an RFC ``5.x.x`` code is declined by that check
    directly (not merely left unclaimed by dispatch order), so calling this
    function out of order, or directly in a test, cannot double-write a note
    :func:`tier0_bounce_mark` already claimed.

    **Target-page resolution mirrors :func:`tier0_do_not_email_mark`
    exactly** (issue athenaeum#692's uid-then-name-fallback): the raw's own
    ``uid`` frontmatter, when present, pins the EXACT target page (an
    unresolvable pin FAILS LOUDLY — logged at WARNING, declines — rather than
    silently falling back to name/alias resolution); otherwise the detected
    address is resolved by name/alias against an existing entity-format page.
    Either way this is an UPSERT onto an EXISTING page only — a brand-new
    address is left to the LLM tiers, it never creates a page.

    Idempotent: once the target page already carries a non-empty
    ``bounced:`` value — whichever producer wrote it, this function included
    on an earlier run — this is a no-op (``(entity, False)``, no rewrite):
    existing evidence, from any producer, is never overwritten by a later,
    possibly differently-worded verdict about the same address. Otherwise
    ``bounced:`` is set to the verbatim diagnostic line the verdict was found
    on, and ``(entity, True)`` is returned.

    Respects *dry_run* exactly like :func:`tier0_bounce_mark` /
    :func:`tier0_do_not_email_mark`: detect and report, never write.
    """
    check = check_tier0_bounce_verdict_conformance(raw.content)
    if not check.conforms:
        return None

    # `conforms` is exactly the conjunction the eligibility list above
    # states, so these are populated together and never None here.
    fact = check.fact
    assert (
        fact is not None and check.observed_at is not None and check.source is not None
    )

    meta, _ = parse_frontmatter(raw.content)
    pinned_uid = _pinned(
        meta, lambda wanted: index.get_by_uid(wanted) is not None, store, config, location
    )
    if pinned_uid:
        existing_path = index.get_by_uid(pinned_uid)
        if existing_path is None or not path_exists(existing_path):
            log.warning(
                "  T0 bounce-verdict: note pins uid %r but it does not "
                "resolve to an existing page — mark NOT placed; falling "
                "through would silently degrade to body prose (fix the "
                "note's uid)",
                pinned_uid,
            )
            return None
        resolved_uid = pinned_uid
    else:
        resolved = index.lookup(fact.identifier)
        if resolved is None:
            # Names no existing entity — this deterministic path only
            # UPSERTS onto an existing page; a brand-new address is left to
            # the LLM tiers, matching tier0_do_not_email_mark's fallback shape.
            log.info(
                "  T0 bounce-verdict: verdict for %r names no existing "
                "entity and pins no uid — leaving to LLM tiers",
                mask_contact_address(fact.identifier),
            )
            return None
        resolved_uid, existing_path = resolved.uid, resolved.path
        if (
            not resolved_uid
            or not path_exists(existing_path)
            or not index.has_entity_format(existing_path)
        ):
            log.warning(
                "  T0 bounce-verdict: verdict for %r matched a non-entity "
                "page %s — mark not placed",
                mask_contact_address(fact.identifier),
                existing_path.name,
            )
            return None

    existing_meta, existing_body = parse_frontmatter(
        read_text(existing_path)
    )
    if not existing_meta:
        return None

    already_verdicted = bool(
        str(existing_meta.get(WIKI_BOUNCED_FIELD, "") or "").strip()
    )

    existing_type = str(existing_meta.get("type", "") or "").strip()
    existing_name = str(existing_meta.get("name", "") or "").strip()
    existing_aliases = existing_meta.get("aliases")
    existing_tags = existing_meta.get("tags")
    entity = WikiEntity(
        uid=resolved_uid,
        type=existing_type,
        name=existing_name,
        aliases=[
            str(a)
            for a in (existing_aliases if isinstance(existing_aliases, list) else [])
            if a
        ],
        access=str(existing_meta.get("access", "internal")),
        tags=[
            str(t)
            for t in (existing_tags if isinstance(existing_tags, list) else [])
            if t
        ],
        created=str(existing_meta.get("created", date.today().isoformat())),
        updated=str(existing_meta.get("updated", date.today().isoformat())),
        body=existing_body,
    )

    if already_verdicted:
        # True no-op: some producer (possibly this one, on an earlier run)
        # already recorded a bounced: value. Do not rewrite, do not clobber
        # existing evidence with a possibly-differently-worded verdict.
        return entity, False

    merged_meta = dict(existing_meta)
    merged_meta[WIKI_BOUNCED_FIELD] = fact.diagnostic

    updated_today = date.today().isoformat()
    merged_meta["updated"] = updated_today
    entity.updated = updated_today

    # Schema-gate the merged frontmatter before write — same guarantee
    # tier0_do_not_email_mark gives, and (like that sibling) BEFORE the
    # dry-run short-circuit, so a dry-run preview also catches a schema
    # violation rather than reporting success on a merge that would fail to
    # write.
    validate_wiki_meta(merged_meta, off_page=off_page_fields(config))

    if dry_run:
        return entity, True

    # Issue athenaeum#2621: a page on a read-only mount is never rewritten.
    # Raises ReadOnlySurfaceError; ``process_one`` turns that into a retained
    # raw (never the "handled, delete it" no-op outcome).
    require_writable_path(
        existing_path, root_arg(store, "knowledge_root"), config, op="tier-0 page update"
    )

    guard = guard_for(
        raw,
        store,
        config,
        root=root_arg(store, "knowledge_root"),
        location=location,
    )
    if guard is not None and not guard.accepts(read_text(existing_path)):
        guard.keep_off(existing_path, index=index)  # athenaeum#4490
        return entity, True

    write_page_text(
        existing_path,
        render_frontmatter(merged_meta) + "\n" + existing_body,
    )
    return entity, True


def tier0_do_not_email_mark(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade = MISSING,
    dry_run: bool = False,
    *,
    config: dict[str, object] | None = None,
    location: str | None = None,
) -> tuple[WikiEntity, bool] | None:
    """Deterministically stamp ``do_not_email: true`` onto an EXISTING wiki
    page's frontmatter from a free-text opt-out statement, LLM-free (issue
    athenaeum#1121).

    Frontmatter is schema-driven and never LLM-authored (the Tier-3 prompts
    explicitly forbid the model from touching it), so a do-not-email
    statement compiled through the ordinary LLM tiers can only ever land as
    body prose — reading, to a human, as an unambiguous opt-out, and reading,
    to :func:`athenaeum.pii.do_not_email_state` (the sole structured
    consumer), as unmarked. This tier-0 step closes that gap the same way
    :func:`tier0_handle_upsert` closes the equivalent gap for source-handle
    seeds: a deterministic merge onto an EXISTING page's frontmatter,
    schema-gated by :func:`validate_wiki_meta`, idempotent, LLM-free.

    Recognition is :func:`athenaeum.pii.detect_do_not_email_fact` — exactly
    one email-shaped token plus a recognized do-not-email instruction or
    reported-opt-out phrase, and NOT a hard-bounce report (that shape belongs
    to :func:`tier0_bounce_mark` exclusively). A statement that is about
    somebody else than the person of its address, or only gives the address
    to write to instead, marks nobody and is asked about
    (``raw.names_another``, athenaeum#4589). A sentence that is not about a person, such as
    "don't email passwords to anybody", marks nobody, also with a ``uid`` (athenaeum#4595). One
    that does not
    conform declines (``None``) and falls through to Tier 1/2/3 with today's
    behaviour intact — nothing here is a new intake schema or a new
    ``type:`` field.

    Target-page resolution mirrors :func:`tier0_handle_upsert`'s shape
    exactly (issue athenaeum#692's uid-then-name-fallback), because a bare
    reported-opt-out statement about an address usually resolves, by name,
    to an ADDRESS-NAMED page — which is frequently not the page the read
    path actually consults for that person. A producer that already knows
    the correct target page pins it explicitly:

    - the raw's own frontmatter carries a ``uid`` → that EXACT page is the
      target, no name/alias resolution involved. A pinned uid that does not
      resolve to an existing page FAILS LOUDLY (logged at WARNING, declines)
      rather than falling through to the LLM tiers and silently degrading to
      body prose — the exact defect this issue exists to close, so silently
      falling through here would reproduce it in a new place.
    - no ``uid`` → resolve the detected email address by name/alias against
      an existing entity-format page, exactly as :func:`tier0_handle_upsert`
      does for a uid-less handle seed. No match declines and falls through
      to Tier 1/2/3 unchanged (a statement about a brand-new address is not
      this function's job — it does not create pages).

    Never writes to the excluded/PII contacts surface (athenaeum#960 forbids
    backfill there; athenaeum#1039's guard flags it) — the wiki page is the
    sole authoring surface for this mark.

    Idempotent: once ``do_not_email`` is already truthy on the existing
    page, this is a no-op (``(entity, False)``, no rewrite, no ``updated``
    bump) — provenance is recorded on first write and never overwritten by
    a later, possibly differently-worded statement about the same address.
    Otherwise ``do_not_email: true``, ``do_not_email_reason`` (the
    statement's own wording), and ``do_not_email_date`` (the raw's
    ``observed_at``, when present) are merged onto the existing frontmatter
    and ``(entity, True)`` is returned.
    """
    meta, body_text = parse_frontmatter(raw.content)
    request = find_do_not_email_request(body_text)
    if request is None or len(request.addresses) != 1 or find_hard_bounce_code(body_text):
        return None
    (address,) = request.addresses

    pinned_uid = _pinned(
        meta, lambda wanted: index.get_by_uid(wanted) is not None, store, config, location
    )
    if pinned_uid:
        existing_path = index.get_by_uid(pinned_uid)
        if existing_path is None or not path_exists(existing_path):
            log.warning(
                "  T0 do-not-email: statement pins uid %r but it does not "
                "resolve to an existing page — mark NOT placed; falling "
                "through would silently degrade to body prose (fix the "
                "statement's uid)",
                pinned_uid,
            )
            return None
        resolved_uid = pinned_uid
    else:
        if request.instead:
            # It is where to write to, so it does not say whose page is meant.
            raw.names_another = True
            raw.address_page = _shown_pages(address, index, store, config)
            return None
        resolved = index.lookup(address)
        if resolved is None:
            # Names no existing entity — this deterministic path only
            # UPSERTS onto an existing page; a brand-new address is left to
            # the LLM tiers, matching tier0_handle_upsert's uid-less
            # fallback shape.
            log.info(
                "  T0 do-not-email: statement for %r names no existing "
                "entity and pins no uid — leaving to LLM tiers",
                mask_contact_address(address),
            )
            return None
        resolved_uid, existing_path = resolved.uid, resolved.path
        if (
            not resolved_uid
            or not path_exists(existing_path)
            or not index.has_entity_format(existing_path)
        ):
            log.warning(
                "  T0 do-not-email: statement for %r matched a non-entity "
                "page %s — mark not placed",
                mask_contact_address(address),
                existing_path.name,
            )
            return None

    if request.of_person is False:
        log.info("  T0 do-not-email: the statement is not about a person \u2014 mark not placed")
        return None
    raw.unclear_request = (
        not request.near
        and request.of_person is None
        and not (request.names and _names_of(existing_path))
    )
    if raw.unclear_request or _is_about_another(request, resolved_uid, existing_path, index):
        raw.names_another = True
        raw.address_page = _shown_pages(address, index, store, config)
        log.info(
            "  T0 do-not-email: the statement may be about somebody else than page %s \u2014 mark "
            "not placed",
            resolved_uid,
        )
        return None

    return mark_do_not_email(
        resolved_uid,
        existing_path,
        reason=request.reason,
        observed_at=meta.get("observed_at"),
        store=store,
        config=config,
        dry_run=dry_run,
        guard_of=lambda: guard_for(
            raw, store, config, root=root_arg(store, "knowledge_root"), location=location
        ),
        index=index,
    )


def _shown_pages(
    address: str,
    index: EntityIndex,
    store: _storage.StorageFacade,
    config: dict[str, Any] | None,
) -> str:
    """The pages with *address* as their name or alias, for a question. Not one in a private
    place: then the question would go there, and not where the owner looks first."""
    shown = []
    for path, uid in index.pages_called(address).items():
        if page_is_private(store, config, uid, index):
            continue
        name = str((parse_frontmatter(read_text(path))[0] or {}).get("name") or "")
        if not name or find_inline_emails(name):
            shown.append(uid or path.name)
        else:
            shown.append(f"{name} ({uid})" if uid else name)
    return ", ".join(shown)


def _is_about_another(
    request: DoNotEmailRequest, uid: str, path: Path, index: EntityIndex
) -> bool:
    """Whether *request*, which has one address, is about somebody else than the page of *uid*
    (athenaeum#4589).

    So it is when it sends the reader to an address of this page, when it names another person
    who has a page, or when none of the names in it is that of this page. A page that is called
    by an address only has no name to compare.
    """
    (address,) = request.addresses
    if request.instead and path in index.pages_called(address):
        return True
    names = _names_of(path)
    local = address.partition("@")[0]
    if names and request.names and not any(_same_name(n, names, local) for n in request.names):
        return True
    said = request.reason
    for name in sorted(names, key=len, reverse=True):
        said = re.sub(rf"\b{re.escape(name)}\b", " ", said, flags=re.I)
    for found in find_inline_emails(said):
        said = said.replace(found, " ")
    folded = said.lower()
    for key, entry in index.items():
        if entry.type != PERSON_TYPE or entry.uid == uid or len(key) < 3 or key not in folded:
            continue
        # A name of one word, such as "Will", counts only when it is written as a name.
        written = key if " " in key else key[:1].upper() + key[1:]
        if re.search(rf"\b{re.escape(written)}\b", said, re.I if " " in key else 0):
            return True
    return False


def _names_of(path: Path) -> list[str]:
    """The name and aliases of the page at *path*, without those that are addresses."""
    meta = parse_frontmatter(read_text(path))[0] or {}
    aliases = meta.get("aliases")
    called = [str(meta.get("name") or ""), *map(str, aliases if isinstance(aliases, list) else [])]
    return [name for name in called if name and not find_inline_emails(name)]


def _name_parts(name: str) -> set[str]:
    return set(re.findall(r"[^\W\d_]+", name.casefold()))


def _same_name(said: str, names: list[str], local: str) -> bool:
    """Whether *said*, a name in a note, can be the person called *names* whose address has the
    local part *local*: all its words are theirs, or it has all of one of their names."""
    words = _name_parts(said)
    own = set().union(*map(_name_parts, names)) | _name_parts(local)
    joined = "".join(re.findall(r"[^\W\d_]+", local.casefold()))
    return any(_name_parts(name) <= words for name in names) or all(
        word in own
        or (len(word) > 2 and word in joined)
        or (len(word) == 1 and any(other.startswith(word) for other in own))
        for word in words
    )


def mark_do_not_email(
    uid: str,
    path: Path,
    *,
    reason: str,
    observed_at: object,
    store: _storage.StorageFacade,
    config: dict[str, Any] | None,
    dry_run: bool = False,
    guard_of: Callable[[], NoteGuard | None] | None = None,
    index: EntityIndex | None = None,
) -> tuple[WikiEntity, bool] | None:
    """Mark the page of *uid* at *path* as not to be emailed: the one writer of the mark.

    *guard_of* gives the guard of the note that says so, when one does: the wording of a note
    stricter than the page does not go on it.

    ``(entity, changed)``; not changed when the page is marked already, which keeps the
    reason and the date it has. ``None`` for a page without frontmatter.
    """
    existing_meta, existing_body = parse_frontmatter(
        read_text(path)
    )
    if not existing_meta:
        return None

    already_marked = bool(existing_meta.get("do_not_email"))

    existing_type = str(existing_meta.get("type", "") or "").strip()
    existing_name = str(existing_meta.get("name", "") or "").strip()
    existing_aliases = existing_meta.get("aliases")
    existing_tags = existing_meta.get("tags")
    entity = WikiEntity(
        uid=uid,
        type=existing_type,
        name=existing_name,
        aliases=[
            str(a)
            for a in (existing_aliases if isinstance(existing_aliases, list) else [])
            if a
        ],
        access=str(existing_meta.get("access", "internal")),
        tags=[
            str(t)
            for t in (existing_tags if isinstance(existing_tags, list) else [])
            if t
        ],
        created=str(existing_meta.get("created", date.today().isoformat())),
        updated=str(existing_meta.get("updated", date.today().isoformat())),
        body=existing_body,
    )

    if already_marked:
        # True no-op: already marked, provenance already recorded. Do not
        # rewrite, do not touch the existing reason/date.
        return entity, False

    merged_meta = dict(existing_meta)
    merged_meta["do_not_email"] = True
    merged_meta["do_not_email_reason"] = reason
    if observed_at is not None:
        merged_meta["do_not_email_date"] = str(observed_at)

    updated_today = date.today().isoformat()
    merged_meta["updated"] = updated_today
    entity.updated = updated_today

    # Schema-gate the merged frontmatter before write — same guarantee
    # tier0_handle_upsert gives, and (like that sibling) BEFORE the dry-run
    # short-circuit, so a dry-run preview also catches a schema violation
    # rather than reporting success on a merge that would fail to write.
    validate_wiki_meta(merged_meta, off_page=off_page_fields(config))

    # Issue athenaeum#2621: a page on a read-only mount is never rewritten.
    # Raises ReadOnlySurfaceError; ``process_one`` turns that into a retained
    # raw (never the "handled, delete it" no-op outcome).
    require_writable_path(
        path, root_arg(store, "knowledge_root"), config, op="tier-0 page update"
    )

    if dry_run:
        return entity, True

    guard = None if guard_of is None else guard_of()
    if guard is not None and not guard.accepts(read_text(path)):
        # athenaeum#4490: the opt-out itself is recorded, so that nobody is written to;
        # the wording and the date of the note go with the note.
        flagged = {**existing_meta, "do_not_email": True, "updated": updated_today}
        write_page_text(path, render_frontmatter(flagged) + "\n" + existing_body)
        guard.keep_off(path, index=index)
        return entity, True

    write_page_text(
        path,
        render_frontmatter(merged_meta) + "\n" + existing_body,
    )
    return entity, True


#: :func:`_pick_correspondent_entity` decline reasons (issue athenaeum#2209).
#: Carried on :class:`_CorrespondentPick` rather than pre-rendered into text
#: so the caller — the only place that knows the masked address — builds the
#: final escalation description.
_DECLINE_SEVERAL_NO_MATCH = "several_no_match"
_DECLINE_NAME_MISMATCH = "name_mismatch"
_DECLINE_LOCAL_PART_MISMATCH = "local_part_mismatch"

#: Characters a human name or an email local part may use as word
#: separators. Stripped entirely when normalizing for a match (so
#: ``jane.doe``, ``jane_doe`` and ``janedoe`` all collapse to ``janedoe``),
#: and split on when tokenizing a page's name into words.
_NAME_MATCH_SEPARATORS_RE = re.compile(r"[.\-_\s]+")


@dataclass(frozen=True)
class _CorrespondentPick:
    """Result of :func:`_pick_correspondent_entity`.

    ``entity`` is the matched page, or ``None`` when nothing may be
    recorded. ``decline_kind``/``decline_names`` are set only when ``entity``
    is ``None`` and the caller must escalate — they carry enough structured
    context for the caller to render a tailored description without this
    function needing to know about masking or :class:`EscalationItem` at all.
    """

    entity: WikiEntity | None
    decline_kind: str = ""
    decline_names: tuple[str, ...] = ()


def _normalize_for_local_part_match(text: str) -> str:
    """Casefold *text* with every name/local-part separator stripped out.

    Shared normalization for both sides of the C2 (design §10.1 step 3)
    comparison: ``Jane-Doe``, ``jane.doe``, ``jane_doe`` and ``janedoe`` all
    collapse to ``janedoe``.
    """
    return _NAME_MATCH_SEPARATORS_RE.sub("", text).casefold()


def _accepted_local_part_forms(name: str) -> set[str]:
    """The local-part strings that count as naming *name*, per issue athenaeum#2209.

    Two forms, built from *name*'s whitespace/separator-delimited tokens:

    - the full token join, normalized (covers "full name", ``first.last``
      and ``firstlast`` as ONE check, since normalizing strips the
      separator that is the only difference between them);
    - ``flast`` — the first token's initial plus the LAST token, normalized.
      For three-or-more tokens this uses the FIRST and LAST tokens only, per
      the issue's rule; the middle token(s) still count toward the full join.

    A single token alone (just a first name, or just a last name) is
    deliberately never one of these forms — :func:`_pick_correspondent_entity`
    relies on that to decline a first-name-only local part.
    """
    tokens = [t for t in _NAME_MATCH_SEPARATORS_RE.split(name.strip()) if t]
    if not tokens:
        return set()
    forms = {_normalize_for_local_part_match("".join(tokens))}
    if len(tokens) >= 2:
        flast = tokens[0][0] + tokens[-1]
        forms.add(_normalize_for_local_part_match(flast))
    return forms


def _local_part_matches_name(
    local_part: str, name: str, aliases: list[str] | None = None
) -> bool:
    """True when *local_part* name-matches *name* or one of *aliases*.

    Strips a ``+tag`` suffix before comparing (``jane.doe+work`` matches
    exactly as ``jane.doe`` would) and never matches an empty local part.
    """
    bare_local = local_part.split("+", 1)[0]
    normalized_local = _normalize_for_local_part_match(bare_local)
    if not normalized_local:
        return False
    forms = set(_accepted_local_part_forms(name))
    for alias in aliases or ():
        forms |= _accepted_local_part_forms(alias)
    return normalized_local in forms


def _pick_correspondent_entity(
    created_people: list[WikiEntity],
    ref: CorrespondentRef,
) -> _CorrespondentPick:
    """Which newly-created person page is the correspondent, or a decline.

    Implements design ``docs/design/attribution-verification.md`` §10.1
    steps 2-3 (step 1 — the resolved-correspondent check — runs in the
    caller, :func:`record_correspondent_contact`, before this is ever
    called, because it needs an :class:`~athenaeum.models.EntityIndex` this
    function does not take):

    - a non-empty ``correspondent_name`` must exact-match (case-insensitive)
      a created page's ``name`` or one of its ``aliases`` — EVEN WHEN only
      one page was created. This is the fix: the old shortcut returned the
      sole created page unconditionally, which is exactly wrong for an intro
      email (the correspondent is the introducer, who already has a page;
      the one page created is the introducee's). No match declines, for one
      page or several.
    - with no name and exactly one created page, the address's local part
      must name-match that page (:func:`_local_part_matches_name`) — a first
      name alone does not count.
    - with no name and SEVERAL created pages, there is nothing to
      disambiguate with: decline. Unchanged from before this issue
      (athenaeum#1948's own behavior).

    Attaching an address to the wrong person is precisely the failure mode
    athenaeum#1948 exists to stop, so every ambiguous case declines the write.
    """
    if not created_people:
        return _CorrespondentPick(entity=None)

    display_name = ref.display_name.strip()
    if display_name:
        wanted = display_name.casefold()
        matches = [
            e
            for e in created_people
            if e.name.strip().casefold() == wanted
            or wanted in {a.strip().casefold() for a in e.aliases}
        ]
        if len(matches) == 1:
            return _CorrespondentPick(entity=matches[0])
        return _CorrespondentPick(
            entity=None,
            decline_kind=_DECLINE_NAME_MISMATCH,
            decline_names=tuple(sorted(e.name for e in created_people)),
        )

    if len(created_people) == 1:
        candidate = created_people[0]
        local_part = ref.address.split("@", 1)[0]
        if _local_part_matches_name(local_part, candidate.name, candidate.aliases):
            return _CorrespondentPick(entity=candidate)
        return _CorrespondentPick(
            entity=None,
            decline_kind=_DECLINE_LOCAL_PART_MISMATCH,
            decline_names=(candidate.name,),
        )

    return _CorrespondentPick(
        entity=None,
        decline_kind=_DECLINE_SEVERAL_NO_MATCH,
        decline_names=tuple(sorted(e.name for e in created_people)),
    )


def _correspondent_question(raw: RawFile, ref: CorrespondentRef) -> EscalationItem:
    """The one question about the correspondent of a note whose writer may not read contact
    details (:mod:`athenaeum.note_rights`): the address is not looked up, and not recorded.
    """
    who = ref.display_name or "its correspondent"
    return EscalationItem(
        raw_ref=raw.ref,
        entity_name=ref.display_name or ref.address,
        conflict_type="classification_failed",
        description=(
            f"The note gives {ref.address} as the address of {who}. The writer of the note "
            f"{NOT_LOOKED_UP} and not recorded. "
            "Answer 'keep it' to record it, or 'dismiss' to drop it. The statement text "
            f"follows so the fact is not lost:\n\n{who} can be reached at {ref.address}."
        ),
    )


def _people_made_before(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade,
    location: str | None,
    knowledge_store: _storage.StorageFacade,
    config: dict[str, object] | None,
) -> list[WikiEntity]:
    """The people whose pages earlier runs made from *raw*. For this run these pages are there
    already, in the wiki or, out of the index, in a private place."""
    progress = progress_of(raw, store, location)
    if not progress.has_written:
        return []
    dest = destination_for_new_entity(
        WikiEntity(uid="", type=PERSON_TYPE, name=""), config, knowledge_store
    )
    reader = _storage.content_reader_for(root_arg(knowledge_store, "knowledge_root"), config)
    paths = [p for uid, _, p in index.pages_of_type(PERSON_TYPE) if progress.made(uid)]
    for folder in {*dest.whole_pages, *([dest.root] if dest.vault is not None else [])}:
        paths += [path for _, path in PageLocator(folder, reader=reader).iter_pages()]
    people = []
    for path in paths:
        meta = parse_frontmatter(read_text(path))[0] if path_exists(path) else {}
        uid, kind = str(meta.get("uid") or ""), str(meta.get("type") or "")
        if progress.made(uid) and kind.strip().casefold() == PERSON_TYPE:
            aliases = meta.get("aliases")
            named = [str(a) for a in aliases] if isinstance(aliases, list) else []
            name = str(meta.get("name") or "")
            people.append(WikiEntity(uid=uid, type=PERSON_TYPE, name=name, aliases=named))
    return people


def record_correspondent_contact(
    result: ProcessingResult,
    *,
    raw: "RawFile | None",
    created_people: list[WikiEntity],
    escalations: list[EscalationItem],
    store: _storage.StorageFacade | None = None,
    index: EntityIndex,
    config: dict[str, object] | None,
    excluded_index: ExcludedRecordIndex | None,
    location: str | None = None,
    knowledge_store: _storage.StorageFacade | None = None,
) -> None:
    """Record the correspondent's address on a page this compile just created, or an earlier
    run of the same note that did not finish (:func:`_people_made_before`).

    Closes the half of athenaeum#859/#884 that was never built (issue
    athenaeum#1948). That design put the ``email -> contact record -> uid ->
    wiki page`` resolution inside the librarian, so a correction keyed on an
    address resolves at tier 0 and no external caller needs the uid. But a
    correspondent met for the FIRST time has no contact record for that chain
    to walk: the correction raises a tier, the prose half creates the person
    page, and nothing ever writes the address down. Every later correction for
    the same person therefore resolves to zero again
    (``email-handle-no-match``) and pays another tier escalation,
    indefinitely — measured at 34 of 40 raised-tier corrections from one
    submitter.

    So: at the moment a person page is created from a note whose frontmatter
    names the correspondent's address, record that address on the page's
    excluded contact record. This is the one point in the pipeline where the
    raw note's frontmatter and the uid it just landed on are both in hand —
    the same property that makes this function's neighbour,
    :func:`~athenaeum.adapter_provenance.record_adapter_provenance_for_pages`,
    live here too.

    Three properties worth stating because each is a thing this must NOT do:

    - **The address never touches the wiki.** It goes to
      :func:`~athenaeum.pii.record_observed_contact_value` and lands only on
      the excluded surface, with provenance pointing at the raw file and usage
      class :data:`~athenaeum.pii.USAGE_CLASS_OBSERVED`. The page body and the
      page frontmatter are not modified here at all.
    - **A contested address is never claimed.** Ownership is checked before
      anything is written (see that function's docstring); a decline writes
      nothing and escalates, which leaves the ambiguous case resolving exactly
      as it does today.
    - **This never creates a page.** It only ever annotates a page some other
      part of this function already decided to write — the athenaeum#884
      zero-match carve-out (a bare ``handle: {email}`` must never auto-create
      a person) is untouched, because the create decision is upstream and the
      significance gate stays voltaire's.

    **athenaeum#2209 — the correspondent shortcut.** Before anything else, this
    checks whether the address already resolves to an EXISTING page via
    :func:`~athenaeum.compile_routing.resolve_correspondent_page` (design
    ``docs/design/attribution-verification.md`` §10.1 step 1). When it does,
    no created page is the correspondent — the address already has an
    owner — and this records and escalates NOTHING. That is the fix for an
    intro email: the correspondent (the ``From`` address) is the introducer,
    who usually already has a page, so the one page a compile creates is the
    introducee's. The old shortcut handed the introducer's address to
    whichever single page got created, regardless of whose it actually was.
    Every escalation raised below shows the address masked
    (:func:`~athenaeum.pii.mask_contact_address`, design §8.1) in both its
    description and its ``entity_name`` — never the raw value, because
    ``_pending_questions.md`` lives in the wiki.

    A surface write that raises does not fail a compile whose wiki writes have already
    landed: it is logged, and the note is kept (``result.retain_raw``), so that the next run
    records the address (athenaeum#4588). The step-1 resolve call
    below is wrapped the same way even though
    :func:`~athenaeum.compile_routing.resolve_correspondent_page` already
    catches internally — belt and suspenders, since this function must never
    propagate.

    *knowledge_store* is the store of the knowledge root the wiki sits in, which the
    correspondent lookup and the attribution check read the contacts surface through;
    ``compile_file._apply_tier3_results`` passes the store it runs under. ``None`` reads it
    through *store*, which is then the knowledge root (athenaeum#3919).
    """
    if raw is None:
        return
    identity_store = knowledge_store if knowledge_store is not None else store
    try:
        root_arg(identity_store, "knowledge_root")
    except Exception:  # fail-open: a refused argument records nothing
        log.warning(
            "  Could not resolve the knowledge root for %s; correspondent address "
            "not recorded (athenaeum#3917)",
            raw.ref,
            exc_info=True,
        )
        return
    ref = correspondent_from_raw(raw)
    if not ref.address:
        return
    before: list[WikiEntity] = []
    if store is not None and identity_store is not None:
        before = _people_made_before(raw, index, store, location, identity_store, config)
        # So that the note is not taken for a dropped one.
        result.handled_no_op |= progress_of(raw, store, location).has_written
        created_people = [*before, *created_people]

    masked = mask_contact_address(ref.address)

    def nobody_made() -> None:
        """Say that the address goes no further, and why (athenaeum#4588)."""
        restricted = raw.note_guard is not None and raw.note_guard.restricted
        log.info(
            "  Correspondent address %s of %s is not recorded: no page of a person was made "
            "from this note",
            WITHHELD if restricted else masked,
            raw.ref,
        )

    def is_private(uid: str) -> bool:
        return page_is_private(identity_store, config, uid, index, location=location)

    def ask(item: EscalationItem, why: str, *others: str) -> None:
        """Queue *item*. When it is about a page that is kept private it names nobody: it says
        *why* the address was not recorded, and the full question is in the private store."""
        uids = [*(entity.uid for entity in created_people), *others]
        places = [
            place
            for uid in uids
            if (place := private_place_of_page(identity_store, config, uid, index,
                                               location=location)) is not None
        ]
        if places:
            made = "\n".join(f"- {e.name} (uid {e.uid})" for e in created_people)
            hidden = without_names(
                identity_store,
                config,
                next(filter(None, places), None),
                [item],
                said=(
                    f"Correspondent address {masked} was not recorded: {why}. The person's page "
                    "is kept in a private store, so nobody is named here."
                ),
                full=(
                    f"The note made these pages:\n{made}\n\nIf the address is theirs, add it to "
                    "their contact record in this store by hand. An answer to the public "
                    "question does not do that."
                ),
                queue_at=location,
                beside={other.raw_ref for other in escalations},
            )
            if hidden is None:  # the open question of this note stands for it too
                return
            item = hidden
        escalations.append(item)

    if not rights_of(raw).may_read():
        question = _correspondent_question(raw, ref)
        if before:  # the caller knows the places of the pages of this run only
            ask(question, "the writer of the note may not read contact details")
        elif created_people:
            escalations.append(question)
        else:
            nobody_made()
        return

    resolved_page: Path | None = None
    try:
        resolved_page = resolve_correspondent_page(
            ref,
            index=index,
            store=identity_store,
            config=config,
            excluded_index=excluded_index,
        )
    except Exception:
        log.warning(
            "  Could not resolve correspondent address for %s; routing guard "
            "disabled for this file (issue athenaeum#2209)",
            raw.ref,
            exc_info=True,
        )
        resolved_page = None

    if resolved_page is not None:
        # Design §10.1 step 1: the address already has an owner. Record
        # nothing, and — unlike every decline below — raise no escalation;
        # there is no question for a human here.
        log.info(
            "  Correspondent address for %s already resolves to %s; "
            "recording nothing (issue athenaeum#2209)",
            raw.ref,
            resolved_page,
        )
        return

    pick = _pick_correspondent_entity(created_people, ref)
    entity = pick.entity
    if entity is None:
        if pick.decline_kind == _DECLINE_SEVERAL_NO_MATCH:
            description = (
                f"Raw file names correspondent {masked} but created "
                f"{len(pick.decline_names)} person pages "
                f"({', '.join(pick.decline_names)}); cannot tell which one "
                "the address belongs to, so it was not recorded on any of "
                "them (issue athenaeum#1948)."
            )
        elif pick.decline_kind == _DECLINE_NAME_MISMATCH:
            description = (
                f"Raw file names correspondent {masked} as "
                f"{ref.display_name!r}, but no created person page's name "
                f"or alias matches it (created: "
                f"{', '.join(pick.decline_names)}); the address was not "
                "recorded on any of them (issue athenaeum#2209)."
            )
        elif pick.decline_kind == _DECLINE_LOCAL_PART_MISMATCH:
            description = (
                f"Raw file names correspondent {masked}; the address's "
                "local part does not name-match the one person page this "
                f"file created ({pick.decline_names[0]!r}), so it was not "
                "recorded (issue athenaeum#2209)."
            )
        else:
            nobody_made()
            return
        ask(
            EscalationItem(
                raw_ref=raw.ref,
                entity_name=ref.display_name or masked,
                conflict_type="ambiguous",
                description=description,
            ),
            "it does not clearly belong to a person whose page this file created",
        )
        return

    # athenaeum#3168: the one point this writer asks where the address goes. A
    # rule with `to: []` discards it: no record, no attribution log row, no
    # parked suspect, nothing derived from the address. The page is unchanged.
    # A routing misconfiguration is not caught here: a refusal from the store
    # propagates, never read as "no rule" (athenaeum#3526).
    from athenaeum import pii as _pii

    # A page in a private place is not named in the log.
    who = "a private page" if is_private(entity.uid) else f"{entity.name} (uid {entity.uid})"
    try:
        contacts_dest = _storage.field_destination(
            identity_store,
            config,
            uid=entity.uid,
            field="emails",
            page_type=entity.type,
            entity_page_type=_pii.entity_page_type,
        )
    except DiscardedPlacement as discarded:
        note_discard(discarded.rule)
        return
    if contacts_dest is None:
        # No rule places the address: the contact record is kept where the
        # contact records of the `pii` class are kept, as it always was.
        contacts_dest = _storage.record_destination(
            identity_store, config, page_type=PII_ENTITY_CLASS
        )
    try:
        # Issue athenaeum#2210: the attribution seam runs HERE, in the
        # caller, before `record_observed_contact_value` is invoked at all —
        # not inside that function. `pii` must not import the L3 sibling
        # `pii_attribution` in any form (that module already imports `pii`
        # at module scope; a reverse edge, even function-local/deferred,
        # would close a 2-node import cycle — see pii.py's own note on
        # `record_observed_contact_value`). Passes the `EntityIndex` this
        # pass already has in hand; the child-C indexes (athenaeum#2215)
        # are memoized against that SAME index object's identity
        # (`pii_attribution._cached_child_c_indexes`), so passing it here
        # still costs no second O(corpus) scan per correspondent. The
        # target of this write is always a freshly created PERSON page
        # (`created_people`/`_pick_correspondent_entity` only ever select
        # from person pages this compile just made), so `target_type` is
        # hardcoded rather than threaded through from a page read.
        attribution_context = pii_attribution.build_attribution_context(
            identity_store,
            config,
            excluded_index=excluded_index,
            entity_index=index,
        )
        av_verdict = pii_attribution.check_contact_attribution(
            ref.address,
            target_uid=entity.uid,
            target_name=entity.name,
            target_type="person",
            source_ref=raw.ref,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            context=attribution_context,
        )
        withheld = pii_attribution.should_enforce_verdict(av_verdict, attribution_context)
        if av_verdict.disposition != pii_attribution.DISPOSITION_PASS:
            pii_attribution.park_suspect(
                attribution_context,
                ref.address,
                av_verdict,
                target_uid=entity.uid,
                target_name=entity.name,
                writer=pii_attribution.WRITER_OBSERVED_CONTACT,
                source_ref=raw.ref,
                shadow=not withheld,
            )
        if withheld:
            # Withheld under the resolved attribution mode (design §9.1,
            # issue athenaeum#2220): D1-narrow in every mode, or — under
            # `enforce`/an `auto`-enforced class — any other suspect
            # verdict. Never mint, never classify: this writer's write
            # primitive is not even called.
            log.info(
                "  Correspondent address for %s is withheld under "
                "the current attribution mode; not recorded (issue "
                "athenaeum#2220)",
                who,
            )
            return
        written = record_observed_contact_value(
            contacts_dest,
            ref.address,
            uid=entity.uid,
            name=entity.name,
            source=raw.ref,
            observed_at=ref.observed_at,
            # The batch index covers one surface; a rule that places the address
            # elsewhere resolves by a scan of that place instead.
            index=(
                excluded_index
                if excluded_index is not None
                and resolved_path(excluded_index.contacts_root) == resolved_path(contacts_dest.root)
                else None
            ),
        )
    except Exception:
        log.warning(
            "  Could not record correspondent address for %s from %s",
            who,
            raw.ref,
            exc_info=True,
        )
        result.retain_raw = result.refused_otherwise = True
        result.skipped.append("correspondent-address-not-recorded")
        return

    if written.outcome == OBSERVED_CONTACT_OTHER_ENTITY:
        ask(
            EscalationItem(
                raw_ref=raw.ref,
                entity_name=entity.name,
                conflict_type="ambiguous",
                description=(
                    f"Correspondent address {masked} on {raw.ref} already "
                    f"belongs to {'/'.join(written.uids)} on the contacts "
                    f"surface, but this file created person page "
                    f"{entity.uid}. No contact record was written (issue "
                    "athenaeum#1948)."
                ),
            ),
            "the contact record of somebody else has it",
            *written.uids,
        )
        return
    if written.outcome == OBSERVED_CONTACT_RECORD_WITHOUT_UID:
        ask(
            EscalationItem(
                raw_ref=raw.ref,
                entity_name=entity.name,
                conflict_type="ambiguous",
                description=(
                    f"Correspondent address {masked} on {raw.ref} is already "
                    "on the contacts surface but no record says whose it "
                    f"is, so it was not claimed for the person page "
                    f"{entity.uid} this file created (issue athenaeum#1948)."
                ),
            ),
            "a contact record without a uid has it, so whose it is cannot be told",
        )
        return
    if written.outcome == OBSERVED_CONTACT_UNREADABLE:
        ask(
            EscalationItem(
                raw_ref=raw.ref,
                entity_name=entity.name,
                conflict_type="ambiguous",
                description=(
                    f"Correspondent address {masked} on {raw.ref} belongs in a contact "
                    "record that cannot be read as text, so it was not recorded for the "
                    f"person page {entity.uid} this file created. The log names the file "
                    "(athenaeum#3999)."
                ),
            ),
            "it belongs in a contact record that cannot be read as text; the log names the file",
        )
        return
    if written.path is not None:
        result.correspondent_contacts_recorded += 1
        log.info(
            "  Recorded correspondent address for %s from %s",
            who,
            raw.ref,
        )


def _all_marked(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade,
    config: dict[str, Any] | None,
    excluded_index: ExcludedRecordIndex | None,
    location: str | None,
) -> bool:
    """Whether *raw* asks not to email somebody and the page of each address is marked so."""
    from athenaeum.identity_resolution import resolve_handle_query

    request = find_do_not_email_request(parse_frontmatter(raw.content)[1])
    if request is None or raw.names_another or not rights_of(raw).may_read():
        return False
    if not request.about:
        return False  # only where to write to instead
    for address in request.about:
        found = resolve_handle_query(
            store,
            store,
            address,
            location=location,
            config=config,
            excluded_index=excluded_index,
            entity_index=index,
        )
        path = index.get_by_uid(found.uid) if found and found.resolved and found.uid else None
        if path is None or not path_exists(path):
            return False
        if not parse_frontmatter(read_text(path))[0].get("do_not_email"):
            return False
    return True


def tier0_marks(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade,
    valid_types: list[str],
    *,
    config: dict[str, Any] | None,
    dry_run: bool = False,
    person_registry: "PersonRegistry | None" = None,
    excluded_index: ExcludedRecordIndex | None = None,
    location: str | None = None,
) -> Tier0Outcome | None:
    """The Tier 0 steps after the structured upsert, for both transports.

    In order: source-handle upsert (athenaeum#486), hard-bounce mark
    (athenaeum#765), bounce verdict (athenaeum#1341), do-not-email mark
    (athenaeum#1121). The first step that takes the file answers; ``None`` means
    none did, and the file goes on to the other tiers unchanged. No step calls a
    model.
    """
    try:
        upsert = (
            tier0_handle_upsert(
                raw,
                index,
                store,
                valid_types,
                dry_run=dry_run,
                person_registry=person_registry,
                config=config,
                location=location,
            )
            if declared_location(raw.content, config) is None
            else None  # its text may go on no page of the wiki (athenaeum#3174)
        )
        if upsert is not None:
            entity, changed = upsert
            log.info(
                "  T0 handle-upsert: %s → %s (%s)",
                entity.name,
                entity.filename,
                "source handles merged" if changed else "no handle delta, no-op",
            )
            return Tier0Outcome(uid=entity.uid if changed else "")

        # Anything that does not conform (ambiguous identifier, a 4.x code,
        # missing observed_at/source) falls through; see the step's docstring.
        bounce_fact = tier0_bounce_mark(
            raw,
            store,
            config=config,
            dry_run=dry_run,
            excluded_index=excluded_index,
            location=location,
        )
        if bounce_fact is not None:
            log.info(
                "  T0 bounce-mark: %s marked non-deliverable on the contacts surface",
                mask_contact_address(bounce_fact.identifier),
            )
            return Tier0Outcome()

        # A note with an RFC 5.x.x code was claimed by the bounce mark above.
        verdict = tier0_bounce_verdict_mark(
            raw, index, store, dry_run=dry_run, config=config, location=location
        )
        if verdict is not None:
            entity, changed = verdict
            log.info(
                "  T0 bounce-verdict: %s → %s (%s)",
                entity.name,
                entity.filename,
                "bounced: stamped" if changed else "already carries a bounced: value, no-op",
            )
            return Tier0Outcome(uid=entity.uid if changed else "")

        opt_out = tier0_do_not_email_mark(
            raw, index, store, dry_run=dry_run, config=config, location=location
        )
        if opt_out is not None:
            entity, changed = opt_out
            log.info(
                "  T0 do-not-email: %s → %s (%s)",
                entity.name,
                entity.filename,
                "do_not_email stamped" if changed else "already marked, no-op",
            )
            return Tier0Outcome(uid=entity.uid if changed else "")
        raw.all_marked = _all_marked(raw, index, store, config, excluded_index, location)
    except ReadOnlySurfaceError as exc:
        return Tier0Outcome(refusal=exc)
    return None
