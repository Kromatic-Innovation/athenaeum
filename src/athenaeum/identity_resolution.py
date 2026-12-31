# SPDX-License-Identifier: Apache-2.0
"""Handle-shaped identity resolution for ``recall`` (issue athenaeum#907).

Gives ``recall`` an exact reverse lookup for a handle-shaped query ("who is
this address?", "is this address still current?") instead of routing it
through similarity search. The response is a structured, JSON-parseable set
of FACTS — the person ``uid``, display name, entity class, and the relevant
per-value fact fields (usage/provenance classification, bounce history,
validity dates).

**Explicit boundary (operator ruling, 2026-08-14, restated from the issue):**
this module returns FACTS, never a permission or action predicate. It must
never surface eligibility, "may contact", or anything resembling
``outreach_eligible`` — that decision belongs to the caller's own policy.
Access control is a separate, deferred question (athenaeum#864); this module
does not implement it, and the ``recallable`` check it performs is
the SAME read-gate ``recall`` already applies to every hit, not a new
authorization layer.

**Detection is deliberately conservative** (:func:`resolve_handle_query`
returns ``None`` — "not handle-shaped" — for anything that does not
unambiguously look like a handle). A query is handle-shaped iff:

(a) it contains EXACTLY ONE email-shaped token (:func:`athenaeum.sensitivity.email_matches`,
    the registry's definition of an address, used here only to detect the token; the matched
    substring is normalized through :func:`athenaeum.contact_patterns.normalize_identifier`
    — the repo's existing identifier comparison — before any lookup), or
(b) the whole trimmed query, with a small closed list of leading/trailing
    interrogative framing removed (:data:`INTERROGATIVE_FRAMING`), EXACTLY
    matches an existing ``registry.json`` handle value. This is why (b) can
    never resolve to a "no-match" disposition: the match is what makes it
    handle-shaped in the first place. A query that merely *looks* like a bare
    token but matches nothing in the registry is not handle-shaped and falls
    through to similarity search unchanged.

Neither branch ever fires for an ordinary keyword/semantic query — the hard
requirement (per the issue) is that a non-handle query produces byte-identical
output to what ``recall`` returned before this module existed.

**Resolution walk** mirrors :func:`athenaeum.corrections._resolve_email_handle`
(NOT imported — that function is scoped to correction-target resolution and
returns a bare :class:`~pathlib.Path`, not a fact record):

- an email/address handle resolves via
  :meth:`athenaeum.pii.ExcludedRecordIndex.all_by_identifier` — the
  ambiguity-PRESERVING accessor. Never ``by_identifier`` (first-match-wins),
  which would silently guess which of several people an address belongs to.
- a registry handle resolves via :func:`athenaeum.corrections_registry.load_registry`
  + :func:`athenaeum.corrections_registry.handle_matches` (both imported — they are
  the general registry primitives, not correction-specific).

Either walk lands on zero, one, or several candidate uids, and the closed
disposition vocabulary (:data:`RESOLUTION_REASONS`) mirrors
``EmailHandleResolution``'s: ``no-match``, ``record-without-uid``,
``ambiguous``, ``orphan-uid`` — plus the ``recallable`` fail-closed
drop, which also reports ``no-match`` (never a distinct reason, since from the
caller's perspective a non-recallable page must look
identical to one that never existed).

**``with_pii`` gating** reuses the athenaeum#885 layer ordering exactly: the
athenaeum#532 ``recallable`` check runs BEFORE any
excluded-surface lookup — a drop triggers ZERO excluded scans.
Only once a page survives it does this module resolve its excluded record
and assemble facts via the athenaeum#883 seam
(:func:`athenaeum.pii.assemble_excluded_read`) — never ``read_entity``,
never a fresh :class:`~athenaeum.models.EntityIndex` beyond
the one already needed to locate the page. The response SHAPE for that
assembly follows the :class:`~athenaeum.pii.EntityRead` /
:class:`~athenaeum.pii.RedactionMarker` precedent exactly: ``with_pii=True``
populates ``contact_values`` (real values plus their facts) and leaves
``redactions`` empty; ``with_pii=False`` populates ``redactions`` (naming each
withheld field and how many values exist — "withheld ≠ absent", the rule
athenaeum#885 established) and leaves ``contact_values`` empty.

Both ``recall`` entry points (:func:`athenaeum.recall_service.recall_search` and
:func:`athenaeum._cmd_query.cmd_recall`) call :func:`resolve_handle_query`
once each — this module holds the one resolution implementation; neither
caller re-derives it.
"""

from __future__ import annotations

import contextvars
import logging
import re
import threading
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.name_mentions import PersonNames

if TYPE_CHECKING:
    # Annotation-only, mirroring the lazy-import convention every module in
    # this read path already follows (`recall_service.py`, `_cmd_query.py`) — the
    # real import stays local to each function that needs it.
    from athenaeum.models import ContentReader, EntityIndex, RawFile
    from athenaeum.person_registry import PersonRegistry, PersonRegistryEntry
    from athenaeum.pii import (
        DoNotEmailState,
        ExcludedRecordIndex,
        IdentifierValidity,
        RedactionMarker,
    )

log = logging.getLogger(__name__)


def _wiki_of(
    store: storage.StorageFacade,
    wiki_store: storage.StorageFacade | None,
    location: str | None,
) -> Path:
    """The wiki directory of a call: *wiki_store*'s wiki at *location*, else *store*'s own."""
    return (store if wiki_store is None else wiki_store).directory("wiki", location=location)


def _email_tokens(text: str) -> list[str]:
    """Every email-shaped token in *text*, in order (D2(a)).

    Query-shape detection is not privacy screening, but it must agree with the
    sensitivity registry on what an address is, so it asks the registry
    (:func:`athenaeum.sensitivity.email_matches`, athenaeum#3525) rather than
    keeping its own pattern. Never used for comparison/lookup — the matched
    substring is normalized through :func:`athenaeum.contact_patterns.normalize_identifier`
    (the repo's existing identifier comparison) before any resolution happens.
    """
    from athenaeum.sensitivity import email_matches

    return [m.value for m in email_matches(text)]


#: Closed list of leading/trailing interrogative framing stripped before
#: comparing a query against a registry handle value (D2(b)). A NAMED
#: constant rather than scattered literals, so the vocabulary has one place
#: to review or extend. Longest-first within each list: `"still current"`
#: must be tried before `"current"` (a suffix of it) or the shorter match
#: would fire first and leave `"still"` dangling.
INTERROGATIVE_FRAMING: dict[str, tuple[str, ...]] = {
    "prefixes": ("whose is", "who owns", "who is", "is"),
    "suffixes": ("still current", "current", "valid", "?"),
}

#: The closed disposition-reason vocabulary for an UNRESOLVED handle (D4),
#: mirroring `EmailHandleResolution`'s reasons minus the `email-handle-`
#: prefix (this module resolves more than one handle shape, so the prefix
#: would be misleading for a registry handle). `resolved` itself is not a
#: member — it is the SUCCESS disposition, carried on `HandleResolution` as
#: `resolved=True, reason=None`, never as a fourth string alongside these.
RESOLUTION_REASONS: tuple[str, ...] = (
    "no-match",
    "record-without-uid",
    "ambiguous",
    "orphan-uid",
)


def _strip_interrogative_framing(query: str) -> str:
    """Strip at most one leading and one trailing framing phrase, longest-first.

    Never raises and never strips more than the closed list in
    :data:`INTERROGATIVE_FRAMING` — an ordinary query with no framing at all
    returns unchanged (modulo surrounding whitespace).
    """
    text = query.strip()
    lowered = text.lower()
    for prefix in INTERROGATIVE_FRAMING["prefixes"]:
        candidate = f"{prefix} "
        if lowered.startswith(candidate):
            text = text[len(candidate) :].strip()
            break
    lowered = text.lower()
    if lowered.endswith("?"):
        text = text[:-1].strip()
        lowered = text.lower()
    for suffix in INTERROGATIVE_FRAMING["suffixes"]:
        if suffix == "?":
            continue  # handled unconditionally above
        candidate = f" {suffix}"
        if lowered.endswith(candidate):
            text = text[: -len(candidate)].strip()
            break
    return text.strip()


def _detect_email_handle(query: str) -> str | None:
    """The lone email-shaped token in *query*, or ``None`` (D2(a)).

    Deliberately conservative: ``None`` unless EXACTLY one token in the whole
    query looks like an email address — a query naming two addresses is not
    a reverse lookup for either of them.
    """
    matches = _email_tokens(query)
    if len(matches) != 1:
        return None
    return matches[0]


def carries_email_shape(text: str) -> bool:
    """True iff *text* contains at least one email-shaped token (athenaeum#1126).

    A thin public wrapper over the same shape check :func:`_detect_email_handle`
    already uses — the sensitivity registry's definition of an address
    (athenaeum#3525), so no module keeps its own email pattern (e.g.
    :mod:`athenaeum.tiers`, which uses this function as its tier-2 fast-path
    gate). Like the module-private detector,
    this is DETECTION only, never comparison/lookup: the substring that makes
    this ``True`` is normalized through :func:`athenaeum.contact_patterns.normalize_identifier`
    downstream, before any resolution happens — see the module docstring.
    """
    return bool(_email_tokens(text))


def sole_email_token(text: str) -> str | None:
    """The lone email-shaped token in *text*, or ``None`` (athenaeum#1126).

    Public alias for :func:`_detect_email_handle`, which already implements
    exactly this: conservative by design, returning ``None`` when *text*
    carries zero OR two-or-more email-shaped tokens (a name naming two
    addresses is not a reverse lookup for either of them). DETECTION only —
    see :func:`carries_email_shape` and the module docstring for why the
    matched substring is never used for comparison/lookup directly.
    """
    return _detect_email_handle(text)


def _registry_handle_matches(registry_entities: dict[str, Any], value: str) -> list[str]:
    """Every uid whose registry handles (any :data:`SOURCE_HANDLE_KEYS` field) carry *value*.

    Scans every source-handle key rather than one, since a handle-shaped
    query (D2(b)) is not told in advance which key it might be — a domain, a
    Slack channel, a LinkedIn URL. Uses
    :func:`athenaeum.corrections_registry.handle_matches`, the SAME exact-match
    primitive :func:`athenaeum.corrections.resolve_target` uses, so this
    resolves identically to what a correction targeting the same handle
    would resolve to. Order is stable (key order in
    :data:`athenaeum.registry.SOURCE_HANDLE_KEYS`, then registry insertion
    order) and de-duplicated.
    """
    from athenaeum import corrections_registry
    from athenaeum.registry import SOURCE_HANDLE_KEYS

    matches: list[str] = []
    for key in SOURCE_HANDLE_KEYS:
        for uid in corrections_registry.handle_matches(registry_entities, key, value):
            if uid not in matches:
                matches.append(uid)
    return matches


@dataclass(frozen=True)
class _Walk:
    """Internal outcome of the identity-resolution walk (D3), pre-audience-check.

    Never returned to a caller of this module — :func:`resolve_handle_query`
    always converts this into a :class:`HandleResolution`.
    """

    kind: str  # "resolved" | "unresolvable"
    uid: str | None = None
    reason: str | None = None
    candidate_uids: tuple[str, ...] = ()


def _walk_email_handle(
    store: storage.StorageFacade,
    value: str,
    *,
    config: dict[str, Any] | None,
    excluded_index: ExcludedRecordIndex | None = None,
    registry_entities: dict[str, Any] | None = None,
    body_email_cache: dict[str, Any] | None = None,
) -> _Walk:
    """``email -> contact record(s) -> uid(s)`` (D3), mirroring `_resolve_email_handle`.

    Deduped by uid, not by record: several records carrying the SAME uid are
    one person described twice, not an ambiguous address.

    *excluded_index* (athenaeum#1124): an already-built
    :class:`~athenaeum.pii.ExcludedRecordIndex` over the ``pii`` contacts
    surface (the same root :func:`athenaeum.pii.contacts_surface_root`
    resolves), for a caller resolving many handles in one process. ``None``
    (the default) builds one here exactly as before — byte-identical to the
    pre-athenaeum#1124 behaviour.
    """
    from athenaeum import pii

    if excluded_index is not None:
        index = excluded_index
    else:
        contacts_root = storage.records_root_for_read(
            store, config, surface_class=pii.PII_ENTITY_CLASS
        )
        index = pii.ExcludedRecordIndex(contacts_root)
    from athenaeum.request_context import internal_listing

    # athenaeum#3486 disposition: resolving a handle to uids is an internal existence
    # lookup, run as the owner; the tool's per-vault gate decides which values leave.
    with internal_listing():
        records = index.all_by_identifier(value)
        uids: list[str] = []
        for record in records:
            uid = pii.uid_on_record(record)
            if uid is not None and uid not in uids:
                uids.append(uid)
    if not records:
        return _walk_email_fallback(
            store,
            value,
            registry_entities=registry_entities,
            body_email_cache=body_email_cache,
        )

    if not uids:
        return _Walk(kind="unresolvable", reason="record-without-uid")
    if len(uids) > 1:
        return _Walk(kind="unresolvable", reason="ambiguous", candidate_uids=tuple(sorted(uids)))
    return _Walk(kind="resolved", uid=uids[0])


def _walk_email_fallback(
    store: storage.StorageFacade,
    value: str,
    *,
    registry_entities: dict[str, Any] | None = None,
    body_email_cache: dict[str, Any] | None = None,
) -> _Walk:
    """Contact store had no match: registry handles, then page-body addresses.

    Registry handles first (``registry.json``, any source-handle key), then
    the build-time body-address sidecar (:func:`athenaeum.registry.lookup_body_email`
    — O(1), no per-query body scan; absent sidecar means no body match).
    Resolved only on a single uid; several uids is ``ambiguous`` with
    ``candidate_uids``; neither source matching keeps ``no-match`` (athenaeum#2714).
    The caller's ``_finish`` then gates ``recallable``/``with_pii``
    exactly as for a contact-store hit.

    *registry_entities* and *body_email_cache* (issue athenaeum#3786) let a
    batch caller load the registry and the sidecar once; ``None`` loads each
    on this call.
    """
    from athenaeum import corrections_registry
    from athenaeum.registry import lookup_body_email

    if registry_entities is None:
        registry_entities = corrections_registry.load_registry(store)
    uids = _registry_handle_matches(registry_entities, value)
    if not uids:
        uids = lookup_body_email(store, value, sidecar_cache=body_email_cache)
    if not uids:
        return _Walk(kind="unresolvable", reason="no-match")
    return _walk_registry_handle(uids)


def _walk_registry_handle(uids: list[str]) -> _Walk:
    """Finish resolving a non-empty registry-handle match set (D3).

    *uids* is never empty here — an empty match set means the query was never
    handle-shaped in the first place (see :func:`resolve_handle_query`), so a
    "no-match" disposition never originates from this function.
    """
    if len(uids) > 1:
        return _Walk(kind="unresolvable", reason="ambiguous", candidate_uids=tuple(sorted(uids)))
    return _Walk(kind="resolved", uid=uids[0])


def _validity_bounds_for_value(
    record_meta: dict[str, Any] | None, value: str
) -> tuple[str | None, str | None]:
    """The ``(valid_from, valid_until)`` bounds for one value on *record_meta*.

    Reads the same two shapes :func:`athenaeum.pii.is_bounced_identifier`
    reads — a per-identifier entry in ``identifier_validity`` first, else the
    record's own top-level bounds when the record's ``identifier:`` IS the
    value asked about. Rendered through
    :func:`athenaeum.models.validity_bound_str` (the same renderer recall's
    ``**Valid:**`` line uses) so a bound compares identically wherever it is
    read. ``None`` (never ``""``) for an unset bound — a clear, parseable
    "no bound recorded" rather than an empty string a consumer must special-case.
    """
    from athenaeum import contact_patterns, pii
    from athenaeum.models import validity_bound_str

    wanted = contact_patterns.normalize_identifier(value)
    for entry in pii.identifier_validity_entries(record_meta):
        if contact_patterns.normalize_identifier(str(entry.get("identifier", ""))) == wanted:
            return (
                validity_bound_str(entry, "valid_from") or None,
                validity_bound_str(entry, "valid_until") or None,
            )
    if (
        isinstance(record_meta, dict)
        and contact_patterns.normalize_identifier(str(record_meta.get("identifier", ""))) == wanted
    ):
        return (
            validity_bound_str(record_meta, "valid_from") or None,
            validity_bound_str(record_meta, "valid_until") or None,
        )
    return (None, None)


@dataclass(frozen=True)
class ContactValueFact:
    """One excluded value's facts — usage/provenance, bounce, validity (AC3).

    Built field-by-field, never via
    :meth:`athenaeum.pii.ContactClassification.to_dict` — that method includes
    ``outreach_eligible`` (AC5's hard "no action predicate" constraint forbids
    it appearing anywhere in this module's output).

    ``do_not_email`` and ``validity`` (issue athenaeum#961) close the field
    gap between this path and ``recall``'s similarity-search excluded-facts
    block: both are the raw, unreduced :meth:`athenaeum.pii.DoNotEmailState.to_dict`
    / :meth:`athenaeum.pii.IdentifierValidity.to_dict` shapes — the same
    objects :func:`athenaeum.recall_service._excluded_block_for_hit` embeds via
    ``do_not_email.to_dict()`` / ``field_validity[position].to_dict()`` — so
    the two ``recall`` paths carry the identical vocabulary rather than a
    hand-picked subset that could drift from it. ``do_not_email`` is a
    per-RECORD fact (the mark is not scoped to one value), so every
    ``ContactValueFact`` for the same record carries the same
    ``do_not_email``. The existing ``valid_from``/``valid_until`` flat bounds
    are UNCHANGED — ``validity`` is additive, not a replacement.
    """

    identifier: str
    usage_class: str
    source: str | dict[str, Any] | None
    observed_at: str | None
    bounced: bool
    valid_from: str | None
    valid_until: str | None
    do_not_email: DoNotEmailState
    validity: IdentifierValidity

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable shape. No ``outreach_eligible`` key — see the class docstring."""
        return {
            "identifier": self.identifier,
            "usage_class": self.usage_class,
            "source": self.source,
            "observed_at": self.observed_at,
            "bounced": self.bounced,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "do_not_email": self.do_not_email.to_dict(),
            "validity": self.validity.to_dict(),
        }


def _assemble_contact_values(
    store: storage.StorageFacade,
    page_path: Path,
    page_fm: dict[str, Any],
    uid: str,
    page_type: str,
    *,
    config: dict[str, Any] | None,
    with_pii: bool,
    usage_classes: Collection[str] | None,
    excluded_index: ExcludedRecordIndex | None = None,
) -> tuple[tuple[ContactValueFact, ...], tuple[RedactionMarker, ...]]:
    """``(contact_values, redactions)`` for a page that survived both Layer-C drops.

    Reuses the athenaeum#883/#885 seam exactly (D6): the page class maps to a
    SURFACE class (:func:`athenaeum.storage.surface_class_for_page_class`), gated
    by :func:`athenaeum.storage.is_excluded` so a class whose surface is the
    ordinary wiki adapter is never scanned as though it were the excluded
    store, then :func:`athenaeum.pii.assemble_excluded_read` — never
    ``read_entity``/``read_entities``, never a second
    :class:`~athenaeum.models.EntityIndex`.

    The EntityRead/RedactionMarker precedent (D5) is a strict either/or:
    ``with_pii=True`` returns real values (plus their bounce/validity facts)
    in ``contact_values`` and an empty ``redactions``; ``with_pii=False``
    returns an empty ``contact_values`` and the field-level redaction markers
    — never both, and never neither when the record holds values.

    *usage_classes* (athenaeum#907 follow-up) restricts which classes'
    values ``assemble_excluded_read`` returns — it filters WITHIN the join,
    the same way it already does for the similarity-search path
    (:func:`athenaeum.recall_service._excluded_block_for_hit`). It cannot widen
    anything and never perturbs the ``with_pii=False`` redaction-marker path,
    since that branch returns before *usage_classes* would apply.

    *excluded_index* (athenaeum#1124): an already-built
    :class:`~athenaeum.pii.ExcludedRecordIndex`, reused ONLY when its
    ``contacts_root`` matches *surface_root* below — a page class whose
    mapped surface differs from the caller's prepared surface (e.g. a
    non-``person`` class routed to its own adapter) still gets a freshly
    built index for its own surface rather than being silently joined
    against the wrong one. ``None`` (the default) builds one here exactly
    as before.
    """
    from athenaeum import pii
    from athenaeum.storage import is_excluded

    surface_class = storage.surface_class_for_page_class(page_type, config)
    if not surface_class or not is_excluded(surface_class, config):
        return (), ()

    surface_root = storage.records_root_for_read(store, config, surface_class=surface_class)
    if excluded_index is not None and excluded_index.contacts_root == surface_root:
        index = excluded_index
    else:
        index = pii.ExcludedRecordIndex(surface_root)
    if with_pii:
        record_path = index.by_uid(uid)
        record_meta = pii.read_bounce_record(record_path) if record_path is not None else None
    else:
        from athenaeum.request_context import internal_listing

        # athenaeum#3486 disposition: a withheld read still needs the record's field
        # names for its redaction markers; no value leaves (``with_pii`` is False).
        with internal_listing():
            record_path = index.by_uid(uid)
            record_meta = pii.read_bounce_record(record_path) if record_path is not None else None

    fields, redactions, classifications = pii.assemble_excluded_read(
        page_path,
        page_fm,
        record_meta,
        surface_class=surface_class,
        config=config,
        include_excluded=with_pii,
        usage_classes=usage_classes,
    )

    if not with_pii:
        return (), redactions

    # Issue athenaeum#961: both facts below come from the shared `pii` state
    # helpers — never re-derived from `record_meta`/`page_fm` here — so this
    # module never grows a second, drift-prone reading of either surface.
    # `do_not_email` is a per-record mark (issue athenaeum#960 converged the
    # wiki-page and excluded-record surfaces into this one call), computed
    # once per record rather than once per value.
    do_not_email = pii.do_not_email_state(record_meta, page_fm)

    values: list[ContactValueFact] = []
    for field_name, field_values in fields.items():
        classified = classifications.get(field_name, [])
        for value, classification in zip(field_values, classified, strict=True):
            valid_from, valid_until = _validity_bounds_for_value(record_meta, value)
            values.append(
                ContactValueFact(
                    identifier=value,
                    usage_class=classification.usage_class,
                    source=classification.source,
                    observed_at=classification.observed_at,
                    bounced=pii.is_bounced_identifier(record_meta, value),
                    valid_from=valid_from,
                    valid_until=valid_until,
                    do_not_email=do_not_email,
                    validity=pii.validity_for_value(record_meta, value),
                )
            )
    return tuple(values), ()


@dataclass(frozen=True)
class HandleResolution:
    """The full answer to a handle-shaped query (D5) — facts, never a predicate.

    Rendered by the caller as
    ``json.dumps(result.to_dict(), indent=2, sort_keys=True)`` and nothing
    else — no prose wrapper, no leading header line (AC6: parseable without
    natural-language interpretation).
    """

    resolved: bool
    reason: str | None
    handle: str
    with_pii: bool
    uid: str | None = None
    display_name: str | None = None
    entity_class: str | None = None
    candidate_uids: tuple[str, ...] = ()
    contact_values: tuple[ContactValueFact, ...] = ()
    redactions: tuple[RedactionMarker, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable shape. Every key here is a fact field — see the module docstring."""
        return {
            "resolved": self.resolved,
            "reason": self.reason,
            "handle": self.handle,
            "uid": self.uid,
            "display_name": self.display_name,
            "entity_class": self.entity_class,
            "candidate_uids": list(self.candidate_uids),
            "contact_values": [value.to_dict() for value in self.contact_values],
            "redactions": [marker.to_dict() for marker in self.redactions],
            "with_pii": self.with_pii,
        }


def _unresolved(handle: str, walk: _Walk, *, with_pii: bool) -> HandleResolution:
    return HandleResolution(
        resolved=False,
        reason=walk.reason,
        handle=handle,
        with_pii=with_pii,
        candidate_uids=walk.candidate_uids,
    )


def _orphan_uid(handle: str, *, with_pii: bool) -> HandleResolution:
    """The uid resolved, but its wiki page is missing or unreadable (D4)."""
    return _unresolved(handle, _Walk(kind="unresolvable", reason="orphan-uid"), with_pii=with_pii)


def _locate_page(
    wiki_store: storage.StorageFacade,
    location: str | None,
    uid: str,
    *,
    entity_index: EntityIndex | None,
    cache_dir: Path | None,
) -> Path | None:
    """Resolve a known *uid* to its entity page, or ``None`` (orphan).

    Thin wrapper over :func:`athenaeum.entity_index_cache.locate_entity_page`
    (issue athenaeum#2181 moved the mechanism there — the one-time filename fast
    path plus the persisted-cache fallback — so this module, :mod:`athenaeum.pii`
    and :mod:`athenaeum.recall_service` share ONE implementation rather than three).
    """
    from athenaeum.entity_index_cache import locate_entity_page
    from athenaeum.storage import content_reader_for

    return locate_entity_page(
        wiki_store,
        uid,
        entity_index=entity_index,
        cache_dir=cache_dir,
        reader=content_reader_for(wiki_store.directory("wiki", location=location).parent),
        location=location,
    )


def _finish(
    store: storage.StorageFacade,
    wiki_store: storage.StorageFacade,
    location: str | None,
    handle: str,
    walk: _Walk,
    *,
    config: dict[str, Any] | None,
    with_pii: bool,
    usage_classes: Collection[str] | None,
    excluded_index: ExcludedRecordIndex | None = None,
    entity_index: EntityIndex | None = None,
    cache_dir: Path | None = None,
    vault_read_allowed: Callable[[str], bool] | None = None,
    contacts: bool = True,
) -> HandleResolution:
    """Turn a resolved/unresolved walk outcome into the full response (D5/D6).

    For a resolved walk: locates the page, applies the athenaeum#532 ``recallable`` filter (D6
    step 3) — a drop reports ``reason="no-match"``, fail-closed, and performs NO
    excluded-surface lookup at all. Only a page that survives it reaches
    :func:`_assemble_contact_values` (D6 step 4).

    **Gating is structurally unaffected by *entity_index*/*excluded_index***
    (athenaeum#1124): both prepared indexes are used ONLY to locate a page
    and, later, an excluded record — never to decide whether the page is
    returned. Step 3 below reads `page_fm` (freshly parsed from disk
    either way) and run unconditionally, strictly BEFORE
    :func:`_assemble_contact_values` is ever reached — a prepared index
    changes what a lookup costs, never what it is permitted to see.
    """
    from athenaeum.models import parse_frontmatter
    from athenaeum.storage import (
        BackendKeyError,
        is_recallable,
        local,
        read_file,
        storage_policy_configured,
    )

    if walk.kind == "unresolvable":
        return _unresolved(handle, walk, with_pii=with_pii)

    uid = walk.uid
    assert uid is not None  # a "resolved" walk always carries a uid

    page_path = _locate_page(
        wiki_store, location, uid, entity_index=entity_index, cache_dir=cache_dir
    )
    if page_path is None:
        return _orphan_uid(handle, with_pii=with_pii)

    try:
        data = read_file(page_path)
        if data is None:
            return _orphan_uid(handle, with_pii=with_pii)
        # Text-mode read, as ``Path.read_text`` did: universal newlines.
        text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
        return _orphan_uid(handle, with_pii=with_pii)
    page_fm, _ = parse_frontmatter(text)

    # D6 step 3 — the athenaeum#532 `recallable` drop, likewise before any excluded lookup.
    page_type = str(page_fm.get("type") or "")
    if storage_policy_configured(config) and not is_recallable(page_type, config):
        return _unresolved(handle, _Walk(kind="unresolvable", reason="no-match"), with_pii=with_pii)

    # athenaeum#3176: a served process asks whether this request's principal
    # holds read on the vault the page's record lives in, before the record is
    # looked up for values. A refusal is the ``with_pii=False`` read.
    if with_pii and vault_read_allowed is not None:
        from athenaeum.storage import surface_read_permitted

        if not surface_read_permitted(
            vault_read_allowed, storage.surface_class_for_page_class(page_type, config), config
        ):
            with_pii = False

    # D6 step 4 — only now does an excluded-surface lookup happen.
    contact_values: tuple[ContactValueFact, ...] = ()
    redactions: tuple[RedactionMarker, ...] = ()
    if contacts:
        contact_values, redactions = _assemble_contact_values(
            store,
            page_path,
            page_fm,
            uid,
            page_type,
            config=config,
            with_pii=with_pii,
            usage_classes=usage_classes,
            excluded_index=excluded_index,
        )

    display_name_raw = page_fm.get("name")
    display_name = str(display_name_raw) if display_name_raw else None

    return HandleResolution(
        resolved=True,
        reason=None,
        handle=handle,
        with_pii=with_pii,
        uid=uid,
        display_name=display_name,
        entity_class=page_type or None,
        contact_values=contact_values,
        redactions=redactions,
    )


def prepare_excluded_index(
    store: storage.StorageFacade,
    *,
    config: dict[str, Any] | None,
    cache_dir: Path | None,
    surface_class: str | None = None,
    uid_only: bool = False,
    filing: bool = False,
) -> ExcludedRecordIndex:
    """The contacts-surface index a handle lookup resolves email handles through.

    *surface_class* indexes another excluded surface instead, for a served read of
    one entity of any class, which also sets *uid_only* so the read never creates an
    erasure key (athenaeum#4229).

    The one place both :func:`resolve_handle_query` (when not handed an index)
    and :func:`resolve_handles` (once per batch, issue athenaeum#3786) build
    it, so the two never drift.

    *cache_dir* given (issue athenaeum#2182): answer from the persisted,
    HMAC-keyed cache in :mod:`athenaeum.contact_index_cache` instead of a
    fresh ``iter_contact_records`` scan + frontmatter parse of every record.
    ``None`` keeps the fresh, lazy, uncached build.

    *filing*, for an uncached build only: the index is for a run that files values, so it
    passes over a record that is not text (athenaeum#3999). A served read must not.
    """
    from athenaeum import pii

    contacts_root = storage.records_root_for_read(
        store, config, surface_class=surface_class or pii.PII_ENTITY_CLASS
    )
    if cache_dir is None:
        return pii.ExcludedRecordIndex(contacts_root, filing=filing)

    from athenaeum.config_core import StorageConfigError
    from athenaeum.contact_index_cache import load_with_stats
    from athenaeum.erasure import key_source_from_config
    from athenaeum.request_context import internal_listing

    try:
        # athenaeum#3477: the configured erasure key source, the same one the
        # retire path invalidates with. A refused configuration reads no key
        # and answers uncached; it never falls back to another key.
        key_source = key_source_from_config(config, store, cache_dir=cache_dir)
    except StorageConfigError as exc:
        log.warning("contact index cache: %s; answering uncached", exc)
        return pii.ExcludedRecordIndex(contacts_root)
    # athenaeum#3486 disposition: an internal listing, run as the owner; the
    # tool's per-vault gate decides which values leave.
    with internal_listing():
        return load_with_stats(
            contacts_root, cache_dir, key_source=key_source, uid_only=uid_only
        )[0]


def uid_record_index(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    cache_dir: Path | None,
    surface_class: str,
) -> ExcludedRecordIndex:
    """The index a join looks one entity's record up in, by uid (athenaeum#4295).

    With *cache_dir* it is the persisted one, which asks for no erasure key; without
    it, the plain index. Both are read as the ambient caller.
    """
    from athenaeum import pii

    root = storage.records_root_for_read(store, config, surface_class=surface_class)
    if cache_dir is None:
        return pii.ExcludedRecordIndex(root)

    from athenaeum.contact_index_cache import PersistedUidIndex

    return PersistedUidIndex(root, cache_dir)


#: The name of the thread a server builds the record indexes on.
WARM_THREAD_NAME = "athenaeum-warm-indexes"

#: The request id of the warm-up's ledger rows on a server, so they read as no request.
WARM_REQUEST_ID = "index-warm-up"


def excluded_record_roots(
    store: storage.StorageFacade, config: dict[str, Any] | None
) -> list[Path]:
    """Each excluded location that holds entity records, once.

    Empty when the records are the pages themselves.
    """

    surfaces = [
        storage.surface_class_for_page_class("person", config),
        *storage.resolve_storage_mapping(config),
        *storage.configured_excluded_read_mapping(config).values(),
    ]
    roots: dict[Path, None] = {}
    for surface in surfaces:
        if surface and storage.is_excluded(surface, config):
            roots[storage.records_root_for_read(store, config, surface_class=surface)] = None
    return list(roots)


def warm_record_indexes(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    surfaces: Sequence[Any],
    reader: ContentReader,
    cache_dir: Path,
    stop: Callable[[], bool] | None = None,
    records: bool = True,
) -> None:
    """Build the persisted indexes uid look-ups read, before a caller waits on one.

    For ``reindex`` and server start (athenaeum#4295). No erasure key source is asked,
    so a key kept in a password manager is never fetched unprompted. *surfaces* and *reader* are the
    extra indexed surfaces and the page reader a look-up would use. Only what changed is parsed, and
    nothing new is read once *stop* answers true. A failure
    is logged and leaves the look-up to read for itself, as it did before. *records*
    false leaves the excluded locations closed, for a server that looks up no record.
    """
    from athenaeum import contact_index_cache, entity_index_cache
    from athenaeum.erasure import key_source_from_config
    from athenaeum.recall_settings import resolve_person_registry_root
    from athenaeum.request_context import background_listing

    def skipped(path: Path, exc: Exception) -> None:
        log.warning("index warm-up: a file was passed over (%s)", type(exc).__name__)

    wiki = _wiki_of(store, None, None)

    def contacts() -> None:
        # A vault that holds whole pages is looked up by uid through the same index.
        whole_pages = [
            *storage.vault_page_roots(config, wiki.parent).values(),
            *(folder for _name, folder in storage.whole_page_folders(config, wiki.parent)),
        ]
        for root in dict.fromkeys([*excluded_record_roots(store, config), *whole_pages]):
            contact_index_cache.load_with_stats(
                root,
                cache_dir,
                # Configured, and never asked here (``ask_key``).
                key_source=key_source_from_config(config, store, cache_dir=cache_dir),
                uid_only=True,
                ask_key=False,
                stop=stop,
                skipped=skipped,
            )

    def pages() -> None:
        entity_index_cache.page_records(
            store,
            cache_dir,
            surfaces,
            reader=reader,
            stop=stop or (lambda: False),
            skipped=skipped,
        )

    def people() -> None:
        # A person registry outside the wiki folder is in no page index.
        root = resolve_person_registry_root(wiki.parent, config)
        if storage.local.probe(root).resolved != storage.local.probe(wiki).resolved:
            entity_index_cache.person_pages_by_uid(storage.dir_view(root), cache_dir, stop=stop)

    builds = [("record", contacts)] if records else []
    for name, build in [*builds, ("page", pages), ("person page", people)]:
        try:
            # No value leaves: what is built is what a look-up would build for itself.
            with background_listing(WARM_REQUEST_ID):
                build()
        except Exception as exc:  # noqa: BLE001 - an optimisation, never fails its caller
            log.warning("index warm-up: the %s index was not built (%s)", name, type(exc).__name__)


def start_warming_record_indexes(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    surfaces: Sequence[Any],
    reader: ContentReader,
    cache_dir: Path,
    seconds: float = 120.0,
    records: bool = True,
) -> threading.Thread:
    """:func:`warm_record_indexes` on a daemon thread that reads nothing new after *seconds*.

    A server's start: it serves at once, and a look-up that arrives first reads for itself.
    """
    deadline = time.monotonic() + seconds

    def run() -> None:
        warm_record_indexes(
            store,
            config,
            surfaces=surfaces,
            reader=reader,
            cache_dir=cache_dir,
            stop=lambda: time.monotonic() >= deadline,
            records=records,
        )

    thread = threading.Thread(
        target=contextvars.copy_context().run,
        args=(run,),
        name=WARM_THREAD_NAME,
        daemon=True,
    )
    thread.start()
    return thread


#: The engine's own callers on the machine that holds the store. Their look-ups do not
#: depend on a grant.
_LOCAL_SYSTEMS = frozenset({"cli", "hook", "scheduled", "librarian"})


def contact_details_readable(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    surface_class: str,
    vault_read_allowed: Callable[[str], bool] | None = None,
    *,
    pinned_off: bool = False,
) -> bool:
    """Whether the ambient caller may learn anything from *surface_class*'s records.

    Asked before any record is looked up, so a caller without the right has the same
    work done whether or not there is a record to find. A surface that is not outside
    the corpus is ordinary wiki content. *pinned_off* is a server that resolves no
    sensitive field for anyone (athenaeum#2383): no grant is asked.
    """
    from athenaeum.request_context import current_caller
    from athenaeum.storage import is_excluded, location_for_class

    if not surface_class or not is_excluded(surface_class, config):
        return True
    if pinned_off:
        return False
    caller = current_caller()
    if caller is None or caller.system_name in _LOCAL_SYSTEMS:
        return True
    location = location_for_class(surface_class, config)
    if vault_read_allowed is not None and not vault_read_allowed(location):
        return False
    return store.read_refusal(location) is None


def resolve_handle_query(
    store: storage.StorageFacade,
    wiki_store: storage.StorageFacade | None,
    query: str,
    *,
    location: str | None = None,
    config: dict[str, Any] | None = None,
    with_pii: bool = False,
    usage_classes: Collection[str] | None = None,
    excluded_index: ExcludedRecordIndex | None = None,
    entity_index: EntityIndex | None = None,
    cache_dir: Path | None = None,
    vault_read_allowed: Callable[[str], bool] | None = None,
    registry_entities: dict[str, Any] | None = None,
    body_email_cache: dict[str, Any] | None = None,
    contacts_pinned_off: bool = False,
) -> HandleResolution | None:
    """The one entry point both ``recall`` implementations call (D7).

    Returns ``None`` when *query* is not handle-shaped (D2) — the caller's
    hard contract is that this is a complete no-op in that case: no lookup of
    any kind has happened, and the caller falls through to its existing
    similarity-search path completely unchanged (byte-identical output).

    Otherwise returns a :class:`HandleResolution` — resolved or not, per D3's
    walk and D6's ``recallable``/``with_pii`` gating, always in that
    order.

    Args:
        store: The knowledge base's store.
        wiki_store: The store whose wiki is read; ``None`` is *store*'s own ``wiki/``.
        location: The wiki surface of *wiki_store*; ``None`` is its default wiki.
        query: The raw recall query string, exactly as the caller received it.
        config: Resolved ``athenaeum.yaml``, threaded to every ``pii``/
            ``storage`` call that needs it.
        with_pii: Whether to include real excluded values (with their facts)
            in the response, or their field-level redaction markers instead.
            Same flag, same semantics, as ``recall(include_sensitive=...)``.
        usage_classes: Restrict resolved excluded values to these usage
            classes (issue athenaeum#866/#907), threaded to the join exactly
            as the similarity-search path already accepts it (see
            :func:`athenaeum.recall_service.recall_search`'s ``usage_classes``
            doc). ``None`` (default) returns every value. Only meaningful with
            *with_pii* — it filters WITHIN the excluded-value join and never
            widens it, and never perturbs the ``with_pii=False``
            redaction-marker path.
        excluded_index: An already-built
            :class:`~athenaeum.pii.ExcludedRecordIndex` over the ``pii``
            contacts surface, for a caller resolving many handles in one
            process (issue athenaeum#1124) — a 22,078-page/12,967-record corpus
            otherwise rebuilds both O(corpus) indexes on EVERY call. ``None``
            (the default, and every pre-athenaeum#1124 caller) builds one
            per call exactly as before; behaviour is byte-identical either
            way. **Staleness (athenaeum#850):** valid only for a read-only
            window — :func:`athenaeum.pii.mark_bounced` mints records and
            merges identifiers onto existing ones, so a caller interleaving
            bounce writes with resolution reads in the same process must
            rebuild or invalidate this index at that boundary rather than
            keep resolving through a now-stale one.
        entity_index: An already-built
            :class:`~athenaeum.models.EntityIndex` over the compiled wiki,
            for the same reason. ``None`` (the default) builds one per call.
            Not subject to the athenaeum#850 staleness concern itself, but a
            long-lived process that also compiles new wiki pages between
            resolutions should rebuild it at that boundary for the same
            reason.
        cache_dir: The athenaeum cache dir. Given (and *entity_index* not),
            a resolved uid is located by its filename (``<uid>-*.md``) when
            exactly one verified page matches, and otherwise through the
            persisted, stat-validated index in
            :mod:`athenaeum.entity_index_cache`, instead of a full
            :class:`~athenaeum.models.EntityIndex` scan. Also (and
            *excluded_index* not, issue athenaeum#2182): the email-handle walk
            answers from the persisted, HMAC-keyed cache in
            :mod:`athenaeum.contact_index_cache` instead of a fresh
            ``iter_contact_records`` scan + frontmatter parse of every
            contact record. ``None`` (the default) keeps both full scans. The
            recall CLI and MCP tool pass it; the librarian's compile-time
            caller does not — that caller's own ``ExcludedRecordIndex`` stays
            exactly as built at `librarian.py`'s entity phase, unaffected by
            this parameter.
        registry_entities: The already-loaded ``registry.json`` entities
            (:func:`athenaeum.corrections_registry.load_registry`), for a caller
            resolving many handles in one process (issue athenaeum#3786).
            ``None`` (the default) loads the registry on this call, as before.
        body_email_cache: A dict kept across calls in one read-only window, so
            the body-address sidecar
            (:func:`athenaeum.registry.lookup_body_email`) loads once for many
            unmatched email handles (issue athenaeum#3786). ``None`` (the
            default) loads it on each call that needs it, as before.

    Gating is unaffected either way: :func:`_finish`'s
    ``recallable`` check runs against frontmatter parsed fresh from disk on
    every call, strictly before any excluded-surface lookup — a prepared
    index changes only what a lookup costs, never what it is allowed to see.
    """
    from athenaeum import corrections_registry

    email_handle = _detect_email_handle(query)
    if email_handle is not None:
        from athenaeum import contact_patterns, pii

        normalized = contact_patterns.normalize_identifier(email_handle)
        if not contact_details_readable(
            store,
            config,
            pii.PII_ENTITY_CLASS,
            vault_read_allowed,
            pinned_off=contacts_pinned_off,
        ):
            # No record is opened. Addresses the wiki itself carries are still found.
            return _finish(
                store,
                store if wiki_store is None else wiki_store,
                location,
                normalized,
                _walk_email_fallback(
                    store,
                    normalized,
                    registry_entities=registry_entities,
                    body_email_cache=body_email_cache,
                ),
                config=config,
                with_pii=False,
                usage_classes=usage_classes,
                entity_index=entity_index,
                cache_dir=cache_dir,
                contacts=False,
            )

        # athenaeum#3176: the sensitive read of a served process is decided
        # per vault BEFORE the contact surface's index is built or any record
        # opened for values. A refusal is the ``with_pii=False`` read.
        if with_pii and vault_read_allowed is not None:
            from athenaeum.storage import surface_read_permitted

            if not surface_read_permitted(vault_read_allowed, pii.PII_ENTITY_CLASS, config):
                with_pii = False

        if excluded_index is None:
            # One index for the whole call: the email walk and the contact
            # value join read the same surface in the same read-only window,
            # so a second scan would only repeat the first. The index loads
            # lazily, and `_assemble_contact_values` still builds its own for
            # a page class mapped to a different surface.
            excluded_index = prepare_excluded_index(store, config=config, cache_dir=cache_dir)
        walk = _walk_email_handle(
            store,
            normalized,
            config=config,
            excluded_index=excluded_index,
            registry_entities=registry_entities,
            body_email_cache=body_email_cache,
        )
        return _finish(
            store,
            store if wiki_store is None else wiki_store,
            location,
            normalized,
            walk,
            config=config,
            with_pii=with_pii,
            usage_classes=usage_classes,
            excluded_index=excluded_index,
            entity_index=entity_index,
            cache_dir=cache_dir,
            vault_read_allowed=vault_read_allowed,
        )

    stripped = _strip_interrogative_framing(query)
    if not stripped:
        return None

    if registry_entities is None:
        registry_entities = corrections_registry.load_registry(store)
    uids = _registry_handle_matches(registry_entities, stripped)
    if not uids:
        # Not handle-shaped: nothing in the registry matches this text, so it
        # is treated as an ordinary query rather than an unresolvable handle.
        return None

    from athenaeum import contact_patterns, pii

    walk = _walk_registry_handle(uids)
    readable = contact_details_readable(
        store, config, pii.PII_ENTITY_CLASS, vault_read_allowed, pinned_off=contacts_pinned_off
    )
    return _finish(
        store,
        store if wiki_store is None else wiki_store,
        location,
        stripped,
        walk,
        config=config,
        with_pii=with_pii and readable,
        usage_classes=usage_classes,
        excluded_index=excluded_index,
        entity_index=entity_index,
        cache_dir=cache_dir,
        vault_read_allowed=vault_read_allowed,
        contacts=readable,
    )


def _batch_entity_index(
    wiki_store: storage.StorageFacade,
    location: str | None,
    cache_dir: Path | None,
    *,
    reader: ContentReader,
) -> EntityIndex:
    """The wiki entity index for one batch (issue athenaeum#3786).

    The persisted, stat-validated index when *cache_dir* is given (the index
    the single-handle path falls back to when a uid's filename does not settle
    it), a full scan otherwise.
    """
    if cache_dir is not None:
        from athenaeum.entity_index_cache import load_entity_index

        return load_entity_index(wiki_store, cache_dir, reader=reader, location=location)
    from athenaeum.storage import load_entity_index as scan_entity_index

    return scan_entity_index(
        wiki_store,
        reader=reader,
        location=location,
    )


def resolve_handles(
    store: storage.StorageFacade,
    wiki_store: storage.StorageFacade | None,
    handles: Iterable[str],
    *,
    location: str | None = None,
    config: dict[str, Any] | None = None,
    with_pii: bool = False,
    usage_classes: Collection[str] | None = None,
    cache_dir: Path | None = None,
) -> Iterator[tuple[str, HandleResolution | None]]:
    """Resolve many handles in one process (issue athenaeum#3786).

    Yields ``(handle, resolution)`` per input, in input order, where
    *resolution* is exactly what :func:`resolve_handle_query` returns for that
    same input on its own: a :class:`HandleResolution` (resolved or not), or
    ``None`` when the input is not handle-shaped.

    The indexes a lookup reads are loaded at most once for the whole batch,
    never once per handle: the contacts-surface index
    (:func:`prepare_excluded_index`), the ``registry.json`` entities, the
    body-address sidecar (on the first email handle with no contact record),
    and the wiki entity index
    (:func:`athenaeum.entity_index_cache.load_entity_index` when *cache_dir*
    is given, a full :class:`~athenaeum.models.EntityIndex` otherwise). The
    contacts, registry and entity indexes load on the first handle; an empty
    batch loads nothing.

    Gating is the single-handle path's, unchanged: every handle goes through
    :func:`resolve_handle_query`, whose ``recallable`` and
    ``with_pii`` checks read each page's frontmatter fresh from disk, strictly
    before any excluded-surface lookup. A prepared index changes what a lookup
    costs, never what it may see.

    **Staleness (athenaeum#850):** the batch is one read-only window. A caller
    that interleaves writes with this generator must start a new batch at
    that boundary.
    """
    from athenaeum import corrections_registry
    from athenaeum.storage import content_reader_for

    wiki = _wiki_of(store, wiki_store, location)
    reader = content_reader_for(wiki.parent)
    excluded_index: ExcludedRecordIndex | None = None
    registry_entities: dict[str, Any] | None = None
    entity_index: EntityIndex | None = None
    body_email_cache: dict[str, Any] = {}

    for handle in handles:
        if excluded_index is None:
            excluded_index = prepare_excluded_index(store, config=config, cache_dir=cache_dir)
        if registry_entities is None:
            registry_entities = corrections_registry.load_registry(store)
        if entity_index is None:
            entity_index = _batch_entity_index(
                store if wiki_store is None else wiki_store, location, cache_dir, reader=reader
            )
        yield (
            handle,
            resolve_handle_query(
                store,
                wiki_store,
                handle,
                location=location,
                config=config,
                with_pii=with_pii,
                usage_classes=usage_classes,
                excluded_index=excluded_index,
                entity_index=entity_index,
                cache_dir=cache_dir,
                registry_entities=registry_entities,
                body_email_cache=body_email_cache,
            ),
        )


def resolve_person_mention(
    mention: str,
    *,
    store: storage.StorageFacade,
    entity_index: "EntityIndex",
    config: dict[str, Any] | None = None,
    registry: "PersonRegistry | None" = None,
    location: str | None = None,
) -> "PersonRegistryEntry | None":
    """Resolve a raw-text person MENTION through the consult-only person
    registry (issue athenaeum#1183 AC2).

    This is the intake-time counterpart to :func:`resolve_handle_query`
    above: that function resolves a `recall` QUERY that looks like a handle
    (an email address, a ``registry.json`` value) to person FACTS. This
    function resolves a plain-text NAME/ALIAS mention encountered during
    intake against the consult-only person registry directly. It never
    inspects handle-shape at all — an ordinary name is exactly what it
    expects.

    **Precedence against *entity_index* — a NON-person collision only.**
    :meth:`~athenaeum.models.EntityIndex.lookup` is a single, ADDRESSED
    name/alias lookup that deliberately KEEPS finding a `type: person` page
    exactly as before athenaeum#1183 (see
    :data:`athenaeum.models.DEMOTED_NAME_MATCH_TYPES`'s docstring) — so on
    today's UNMIGRATED corpus, *entity_index* finding *mention* is the
    ORDINARY case, not a reason to defer. This function only declines to a
    hit whose type is something OTHER than ``person`` — a genuine name
    collision with a different entity (the operator's own worked example:
    a `type: project` repo and a `type: person` sharing a name), where that
    other entity is authoritative and this function must not silently
    shadow it with a person hit instead. A `person`-typed hit, or no hit at
    all, both fall through to the registry consult below — this is what
    makes the consult ENGAGE on today's corpus rather than only after
    athenaeum#1247's relocation (which merely removes the entity_index hit
    entirely, an already-handled case: no hit -> straight to the registry).

    *registry* lets a caller thread an already-built
    :class:`~athenaeum.person_registry.PersonRegistry` (the O(corpus) scan
    cost paid once per run, mirroring *entity_index* itself). ``None`` (the
    default) builds one from :func:`athenaeum.recall_settings.resolve_person_registry_root`
    — the root is the parent of the store's wiki (at *location*), matching the convention
    :func:`athenaeum.compile_file.process_one` already uses for
    ``screen_raw_for_read``.

    Returns the matched :class:`~athenaeum.person_registry.PersonRegistryEntry`,
    or ``None`` when *mention* belongs to a different, non-person entity, or
    matches nothing in either index.
    """
    hit = entity_index.lookup(mention)
    if hit is not None and hit.type != "person":
        return None

    if registry is None:
        from athenaeum.person_registry import PersonRegistry as _PersonRegistry
        from athenaeum.recall_settings import resolve_person_registry_root

        base = store.directory("wiki", location=location).parent
        root = resolve_person_registry_root(base, config)
        registry = _PersonRegistry(root)

    return registry.lookup(mention)


def match_person_mentions(
    raw: "RawFile",
    store: storage.StorageFacade,
    entity_index: "EntityIndex",
    registry: "PersonRegistry",
    *,
    location: str | None = None,
) -> list["PersonRegistryEntry"]:
    """Find every person-registry name/alias mentioned in *raw*'s content,
    word-boundary matched (issue athenaeum#1183 AC2).

    The person-specific analogue of
    :func:`athenaeum.tiers.tier1_programmatic_match`, scoped to the (much
    smaller) person-registry key set rather than the general entity index.
    Historically (issue athenaeum#1183) `type: person` was withheld from
    that index's matching surface entirely (the since-removed
    ``DEMOTED_NAME_MATCH_TYPES`` — athenaeum#1597 AC1 follow-on), so tier1
    could never find one; tier1 can match a person page again now.
    This function is still called FIRST regardless (see the call site's
    comment in ``librarian.py``'s ``process_one``): on an unmigrated
    corpus it and tier1 match the exact same underlying data via the same
    literal-substring mechanism, so this being cheaper (zero LLM calls) and
    running first costs nothing tier1 could otherwise have won. Deliberately
    does NOT apply tier1's junk-name / mention-density gates: those are
    tuned for the general wiki's broad, sometimes-noisy vocabulary; the
    person registry is a small, curated set of real names an operator's CRM
    already knows about, where that tuning does not earn its keep.

    Each word-boundary hit is re-verified through :func:`resolve_person_mention`
    (the single source of truth for the "a same-named non-person entity is
    authoritative" precedence rule), so a collision with a differently-typed
    page is silently excluded here exactly as it would be from a single
    lookup — this function does not duplicate that rule, it reuses it.

    Returns matched entries in registry-key order, deduplicated by uid (a
    name and one of its own aliases both matching yields the entry once).
    """
    content_lower = raw.content.lower()
    seen_uids: set[str] = set()
    hits: list[PersonRegistryEntry] = []
    person_names: PersonNames | None = None
    for name_key, entry in registry.items():
        if len(name_key) < 3 or entry.uid in seen_uids:
            continue
        if name_key not in content_lower:
            continue
        pattern = re.compile(r"\b" + re.escape(name_key) + r"\b", re.IGNORECASE)
        if not pattern.search(raw.content):
            continue
        # athenaeum#4511: the same rule tier 1 applies to a one-word name.
        if len(name_key.split()) == 1:
            if person_names is None:
                person_names = PersonNames((k, e.uid) for k, e in registry.items())
            total, counted, reasons = person_names.standalone(
                raw.content, name_key, entry.uid
            )
            if not counted:
                log.info(
                    "person hint skipped (issue athenaeum#4511): key=%r file=%s "
                    "mentions=%d counted=0 reason=%s",
                    name_key,
                    raw.ref,
                    total,
                    "; ".join(reasons),
                )
                continue
        resolved = resolve_person_mention(
            name_key,
            store=store,
            location=location,
            entity_index=entity_index,
            registry=registry,
        )
        if resolved is None:
            continue
        seen_uids.add(resolved.uid)
        hits.append(resolved)
    return hits
