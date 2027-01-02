# SPDX-License-Identifier: Apache-2.0
"""Deterministic name-collision detection over the compiled wiki (issue athenaeum#1170 AC2).

Before this issue, the create-path gate (:mod:`athenaeum.tiers`'s
``validate_create_name`` / ``gate_create_name_classifications``, this same
issue's AC1) is the ONLY thing that stops a colliding ``name:`` from being
minted going forward — it has no way to find collisions that already exist
on disk (from before the gate shipped, or from a hand-authored page). This
module is that other half: a nightly, deterministic, EXACT-``name:``-match
scan over ``wiki/*.md`` — no LLM, no vectors, no network — that groups pages
by ``(name, type)`` and reports every group with more than one page as a
:class:`NameCollision`.

Deliberately separate from the comparator-based wiki-page dedup pass
(:mod:`athenaeum.wiki_dedupe`): that pass is expensive (vector/LLM-based)
and, per its own module docstring, under repair. A same-name collision is
categorically different from a semantic-similarity cluster — two pages
literally sharing a ``name:`` key make the wiki's own name index ambiguous
regardless of what an embedding says about their content — and detecting it
costs nothing (a glob + a dict grouping). Keeping this scan as its own
phase, called independently from :mod:`athenaeum.librarian`, means a
wiki-dedup failure can never suppress this detector and vice versa.

This module only DETECTS and CLASSIFIES. Resolution reuses the existing
decision-queue and fold machinery in :mod:`athenaeum.merge_resolution` — see
:func:`resolve_name_collisions`, which is the only function here that
writes anything.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from athenaeum import storage
from athenaeum.audit_on_touch import audit_on_touch
from athenaeum.comparator import VERDICT_DUPLICATE, compare_pages, page_from_path
from athenaeum.decision_framing import DROPPED_FIELDS_MARKER
from athenaeum.dedupe import owner_signal
from athenaeum.merge_drop_guard import (
    AUDIT_BOOKKEEPING_KEYS,
    CANONICAL_ONLY_KEYS,
    FOLD_WIDENED_KEYS,
    NEVER_ADOPTED_KEYS,
    VISIBILITY_KEYS,
    digest_sentence,
    draft_was_edited,
    dropped_fields,
    is_empty,
    listed,
    value_key,
)
from athenaeum.merge_privacy import merge_texts
from athenaeum.merge_resolution import resolve_merge, same_file
from athenaeum.merge_settings import (
    resolve_rejected_merge_cooldown_days,
    resolve_reversible_verdict_auto_apply_enabled,
)
from athenaeum.models import (
    is_tombstone,
    parse_frontmatter,
    render_frontmatter,
    resolve_page_type,
    slugify,
)
from athenaeum.owner_settings import owner_addresses, resolve_owner
from athenaeum.pending_merges import (
    NAME_COLLISION_RATIONALE_PREFIX,
    parse_pending_merges,
    supersede_pending_merges,
    write_pending_merge,
)
from athenaeum.prior_rulings import all_pairs_rejection_lapsed, load_prior_rulings, match_rulings
from athenaeum.registry import collect_handles, identity_handle_keys
from athenaeum.storage import BackendKeyError, dir_view, local, read_file
from athenaeum.stuck_ledger import load_uncompared_names, write_uncompared_names
from athenaeum.t1_census import T1_UNSCREENED_NAME_COLLISION, get_t1_census

#: Storage failures that mean "this page could not be read" (the old ``OSError`` branches).
_READ_ERRORS = (OSError, local.LocalRefusal, BackendKeyError)


def _read_page_text(path: Path) -> str:
    """The UTF-8 text of the page at *path*; raises like ``Path.read_text`` did on
    anything unreadable (``OSError`` family, ``UnicodeDecodeError``)."""
    raw = read_file(path)
    if raw is None:
        raise FileNotFoundError(str(path))
    return raw.decode("utf-8")

if TYPE_CHECKING:
    # Annotation-only (issue athenaeum#1627) — the real import (inside
    # ``athenaeum.pending_merges``'s own audit hook) stays deferred, so this
    # module pays nothing extra for it.
    from athenaeum.audit_on_touch import AuditOnTouchCounters

    # Annotation-only (issue athenaeum#2364): both only ever appear in a
    # string-deferred signature/return annotation below (`from __future__
    # import annotations` is active at the top of this module) — neither is
    # constructed or inspected by this module's own runtime code, so there
    # is nothing to pay for by keeping them out of the real import set.
    from athenaeum.comparator import ComparatorPage, CompareOutcome  # noqa: F401
    from athenaeum.provider import LLMBackend

log = logging.getLogger(__name__)

#: Frontmatter keys ignored when comparing an "adds nothing" page's
#: frontmatter against the canonical page's (issue athenaeum#1170 AC2):
#: identity/provenance fields that differ between two pages BY
#: CONSTRUCTION (every page has its own ``uid``, its own ``created``/
#: ``updated`` stamps, etc.) and therefore carry no signal about whether the
#: page adds substantive content the canonical page lacks. The engine's own
#: bookkeeping differs between copies for the same reason (athenaeum#4153).
_IGNORED_FRONTMATTER_KEYS = AUDIT_BOOKKEEPING_KEYS | {
    "recorded_at",
    "observed_at",
    "uid",
    "name",
    "created",
    "updated",
    "source",
    "aliases",
}


@dataclass(frozen=True)
class _MergedDraft:
    """The draft a name-collision proposal stores, and what it leaves out."""

    text: str
    #: Fields where two pages hold different values (the draft keeps the first).
    conflicts: tuple[str, ...]
    #: Fields holding a value on some source page that the draft does not carry.
    dropped: tuple[str, ...]


def _field_source(meta: dict[str, Any], key: str) -> object:
    """The source *meta* records for the whole field *key* (or for the page)."""
    per_field = meta.get("field_sources")
    entry = per_field.get(key) if isinstance(per_field, dict) else None
    return meta.get("source") if entry is None else entry


def _item_sources(meta: dict[str, Any], key: str) -> dict[str, object]:
    """``{item key: source}`` for one list field of one page, where recorded."""
    entry = _field_source(meta, key)
    if isinstance(entry, list):
        return {
            value_key(record["value"]): record["source"]
            for record in entry
            if isinstance(record, dict) and "value" in record and "source" in record
        }
    if entry is None:
        return {}
    return {value_key(item): entry for item in listed(meta.get(key))}


def _union_metas(
    canonical: dict[str, Any], others: list[dict[str, Any]]
) -> tuple[dict[str, Any], set[str]]:
    """Union *others* into a copy of *canonical*; returns it and the conflicts.

    Lists are unioned. A scalar (or mapping) field takes the first non-empty
    value, canonical page first; a later, different value is a conflict. Each
    adopted value brings the source its page records for it.
    """
    merged = dict(canonical)
    conflicts: set[str] = set()
    raw_sources = canonical.get("field_sources")
    field_sources = dict(raw_sources) if isinstance(raw_sources, dict) else {}
    sources_changed = False
    contributors = [canonical]
    for meta in others:
        if any(meta.get(k) != canonical.get(k) for k in VISIBILITY_KEYS):
            continue
        for key, value in meta.items():
            if key in CANONICAL_ONLY_KEYS | FOLD_WIDENED_KEYS | NEVER_ADOPTED_KEYS:
                continue
            if key in VISIBILITY_KEYS or is_empty(value):
                continue
            held = merged.get(key)
            if isinstance(value, list) or isinstance(held, list):
                items = list(listed(held))
                have = {value_key(item) for item in items}
                added = []
                for item in listed(value):
                    if value_key(item) not in have:
                        have.add(value_key(item))
                        added.append(item)
                if not added:
                    continue
                merged[key] = items + added
                records: dict[str, object] = {}
                for page in (*contributors, meta):
                    for item_key, source in _item_sources(page, key).items():
                        records.setdefault(item_key, source)
                if records:
                    field_sources[key] = [
                        {"value": item, "source": records[value_key(item)]}
                        for item in merged[key]
                        if value_key(item) in records
                    ]
                    sources_changed = True
            elif is_empty(held):
                merged[key] = value
                source = _field_source(meta, key)
                if source is not None and source != _field_source(canonical, key):
                    field_sources[key] = source
                    sources_changed = True
            elif held != value:
                conflicts.add(key)
        contributors.append(meta)
    if sources_changed:
        merged["field_sources"] = field_sources
    return merged, conflicts


#: Keys the owner-address guard (athenaeum#1739) filters.
_EMAIL_KEYS = ("emails", "alt_emails")


def _withheld_addresses(
    canonical_meta: dict[str, Any], config: dict[str, Any] | None
) -> set[str]:
    """Owner addresses that must not be written onto *canonical_meta*'s page.

    Asked the way :func:`athenaeum.dedupe._merge_meta` asks it: empty when no
    owner is configured or the page is the owner's own.
    """
    owner = resolve_owner(config)
    if not owner or owner_signal(canonical_meta, owner) is not None:
        return set()
    return owner_addresses(owner)


def _withhold_addresses(meta: dict[str, Any], withheld: set[str]) -> None:
    """Remove the owner's addresses from the draft *meta* (athenaeum#1739)."""
    for key in _EMAIL_KEYS:
        values = listed(meta.get(key))
        kept = [v for v in values if str(v).strip().lower() not in withheld]
        if len(kept) == len(values):
            continue
        meta[key] = kept
        per_field = meta.get("field_sources")
        if isinstance(per_field, dict) and isinstance(per_field.get(key), list):
            records = [
                r
                for r in per_field[key]
                if str(r.get("value", "")).strip().lower() not in withheld
            ]
            meta["field_sources"] = {**per_field, key: records}


def _merged_draft(
    collision: NameCollision,
    canonical: CollisionPage,
    config: dict[str, Any] | None,
) -> _MergedDraft:
    """Build the proposal draft: canonical body, union of every page's fields.

    When nothing is added the draft is the canonical page's own text, verbatim,
    so approving it changes only the alias bookkeeping (athenaeum#4152).
    """
    try:
        text = _read_page_text(canonical.path)
    except (*_READ_ERRORS, UnicodeDecodeError):
        return _MergedDraft(canonical.body, (), ("(unreadable page)",))
    meta, body = parse_frontmatter(text)
    others: list[dict[str, Any]] = []
    unreadable = False
    for page in collision.pages:
        if page.path == canonical.path:
            continue
        other = _page_frontmatter(page)
        if other is None:
            unreadable = True
        else:
            others.append(other)
    merged, conflicts = _union_metas(meta, others)
    _withhold_addresses(merged, _withheld_addresses(meta, config))
    dropped = dropped_fields(merged, others) | conflicts
    if unreadable:
        dropped.add("(unreadable page)")
    if merged != meta:
        text = render_frontmatter(merged) + body
    return _MergedDraft(text, tuple(sorted(conflicts)), tuple(sorted(dropped)))


def union_page_text(
    canonical_text: str, other_texts: list[str], *, config: dict[str, Any] | None = None
) -> str:
    """*canonical_text* with every other page's frontmatter fields unioned into it.

    The scan's own draft rule, for another writer that folds pages together
    (athenaeum#4152). The canonical body is unchanged, and the text is returned
    verbatim when nothing is added. A field it cannot carry (a conflicting
    value, a more restricted page) is left for the fold to refuse.
    """
    meta, body = parse_frontmatter(canonical_text)
    if not meta:
        return canonical_text
    others = [dict(parse_frontmatter(text)[0]) for text in other_texts]
    merged, _conflicts = _union_metas(meta, others)
    _withhold_addresses(merged, _withheld_addresses(meta, config))
    return canonical_text if merged == meta else render_frontmatter(merged) + body


@dataclass(frozen=True)
class CollisionPage:
    """One page participating in a :class:`NameCollision`."""

    path: Path
    uid: str
    name: str
    type: str | None
    body: str


@dataclass(frozen=True)
class NameCollision:
    """A group of >= 2 wiki pages sharing a ``(name, type)`` key."""

    name: str
    type: str | None
    pages: tuple[CollisionPage, ...]


def _normalize_body(body: str) -> str:
    """Whitespace-trimmed body text, for empty/substring comparisons.

    Deliberately minimal (``strip()`` only, no whitespace collapsing) — the
    inputs being compared are two on-disk page bodies rendered by the same
    pipeline, not free-form user text, so an over-eager normalization would
    risk masking a real content difference. Err toward :func:`classify_collision`
    reporting ``ambiguous``, per this module's own stated bias.
    """
    return body.strip()


def scan_name_collisions(
    store: storage.StorageFacade,
    *,
    location: str | None = None,
    into: list[CollisionPage] | None = None,
) -> list[NameCollision]:
    """Scan the store's wiki for pages that share a ``(name, type)`` key.

    Mirrors :meth:`athenaeum.models.EntityIndex._load`'s traversal exactly: a
    flat (non-recursive) glob of ``*.md`` directly under the wiki,
    skipping ``_``-prefixed sidecars (``_pending_merges.md``,
    ``_pending_questions.md``, ...); a page that cannot be read (``OSError``/
    ``UnicodeDecodeError``) or carries no parseable/no frontmatter at all is
    silently skipped, never raised — exactly that index's own tolerance, so
    this scan never trips over the same malformed file the rest of the
    pipeline already tolerates. A page with no ``name:`` frontmatter key is
    likewise skipped (nothing to key a collision group on). A page already
    carrying the issue athenaeum#716 tombstone stamp (``status: folded`` —
    :func:`athenaeum.models.is_tombstone`) is also skipped (issue athenaeum#716
    cross-lane fix): a tombstone is not live content — it is excluded from
    every index and invisible to ``recall`` on the same grounds
    (:mod:`athenaeum.storage`'s ``embedded: false`` predicate) — so it must
    not compete for a ``(name, type)`` slot either. Before this fix, a
    successful ``fold-into-existing`` approve (this issue's own tombstone-
    instead-of-delete change) left the folded-away source's file on disk
    still sharing its ``name:``/``type:`` with the canonical page it was
    folded into, so every later scan re-detected the same pair as a
    "collision" forever — and because the tombstone's three new frontmatter
    keys (``status``/``folded_into``/``embedded``) are not identity/
    provenance keys :func:`classify_collision` already ignored, it
    classified the pair ``ambiguous`` rather than re-merging it: no crash,
    no corruption, but a permanent false-positive queued item. Skipping
    tombstones here removes them from every collision GROUP entirely
    (rather than, say, adding those three keys to
    :data:`_IGNORED_FRONTMATTER_KEYS`, which would still let a tombstone
    occupy a group slot and compete for canonical-page tiebreaks) — the
    same page now groups alone, ``scan_name_collisions`` never reports it as
    a group of >= 2, and a post-fold re-scan correctly finds nothing left to
    resolve for that pair. See
    ``tests/test_name_collisions_1170.py::
    TestResolveNameCollisionsIdempotency::test_second_run_after_automerge_finds_no_collision``.

    Grouping key is ``(name.strip().lower(), resolved_type)`` — case-
    insensitive on the name (matching :meth:`EntityIndex.lookup`'s own
    case-folding), and *scoped by type* via :func:`athenaeum.models.resolve_page_type`
    (the same canonical type resolver ``EntityIndex._load`` uses) so a
    same-name-different-type pair — the ``type: project`` repo vs. the
    ``type: person`` example this issue's AC1 also carves out — is never
    treated as a collision. A page with no ``type:`` frontmatter groups
    under the ``None`` type key, same "explicit sentinel, not an empty
    string" convention :class:`~athenaeum.models.IndexEntry` uses.

    Returns only groups with more than one page, fully deterministically
    ordered: pages within a group sorted by path, and groups themselves
    sorted by ``(name, type)``. With *into*, every live named page read is
    appended to it.
    """
    wiki_path = store.directory("wiki", location=location)
    pages: list[CollisionPage] = [] if into is None else into
    view = dir_view(wiki_path)
    names = sorted(
        m.key.name
        for m in view.pages.list(hidden=True)
        if "/" not in m.key.name and not m.key.name.startswith("_")
    )
    for page_name in names:
        fpath = wiki_path / page_name
        try:
            text = _read_page_text(fpath)
        except (*_READ_ERRORS, UnicodeDecodeError):
            continue
        meta, body = parse_frontmatter(text)
        if not meta:
            continue
        if is_tombstone(meta):
            # Issue athenaeum#716 cross-lane fix: a tombstone is not live
            # content and must not compete for a (name, type) slot — see
            # this function's own docstring for the false-positive this
            # closes.
            continue

        uid_raw = meta.get("uid", "")
        name_raw = meta.get("name", "")
        if not name_raw:
            continue
        uid = str(uid_raw)
        name = str(name_raw)

        page_type = resolve_page_type(meta)
        entry_type = page_type if page_type else None

        pages.append(
            CollisionPage(path=fpath, uid=uid, name=name, type=entry_type, body=body)
        )
    groups: dict[tuple[str, str | None], list[CollisionPage]] = {}
    for page in pages:
        key = (page.name.strip().lower(), page.type)
        groups.setdefault(key, []).append(page)

    collisions: list[NameCollision] = []
    for (_name_key, type_key), pages in groups.items():
        if len(pages) < 2:
            continue
        pages_sorted = tuple(sorted(pages, key=lambda p: str(p.path)))
        collisions.append(
            NameCollision(name=pages_sorted[0].name, type=type_key, pages=pages_sorted)
        )
    collisions.sort(key=lambda c: (c.name.strip().lower(), c.type or ""))
    return collisions


def canonical_page(collision: NameCollision) -> CollisionPage:
    """Pick the substantive page in *collision*.

    Deterministic tiebreak (issue athenaeum#1170 AC2): longest normalized body
    first, then lexicographically smallest path — never LLM/heuristic
    judgment, so the same corpus always yields the same canonical page.
    """

    def _sort_key(page: CollisionPage) -> tuple[int, str]:
        return (-len(_normalize_body(page.body)), str(page.path))

    return sorted(collision.pages, key=_sort_key)[0]


def _page_frontmatter(page: CollisionPage) -> dict[str, object] | None:
    """Re-read *page*'s frontmatter from disk for :func:`classify_collision`.

    :class:`CollisionPage` deliberately carries only ``body`` (the content
    that matters for the empty/substring check) — frontmatter is read here,
    on demand, only when a classification actually needs to compare it.

    Returns ``None`` — an EXPLICIT, distinguishable sentinel, never ``{}``
    — on a read/parse failure (issue athenaeum#1170 code review). An earlier
    version of this function degraded a failed read to ``{}`` on the
    reasoning that "an empty frontmatter can never look like it's missing a
    key the canonical page has". That is true, but it is optimizing for the
    wrong direction on the page that is about to be DELETED: in
    :func:`classify_collision`, a NON-canonical page's ``{}`` frontmatter
    makes its ``for key, value in other_meta.items()`` loop never run, and
    the only remaining check (the body substring test) passes trivially
    when the page's body is also empty — so a page whose frontmatter could
    not be read would be classified ``unambiguous`` and, with auto-merge
    on, folded away and ``git rm``'d WITHOUT its content ever actually
    being compared. That is exactly the outcome this module's own docstring
    says to err against: "a false 'ambiguous' costs a human glance; a false
    'unambiguous' destroys content." Returning ``None`` instead lets
    :func:`classify_collision` treat "could not read" as its own case —
    unreadable implies uncompared implies never safely absorbable — rather
    than silently indistinguishable from "genuinely has no frontmatter".
    """
    try:
        text = _read_page_text(page.path)
    except (*_READ_ERRORS, UnicodeDecodeError):
        return None
    meta, _ = parse_frontmatter(text)
    return meta if isinstance(meta, dict) else {}


def classify_collision(collision: NameCollision) -> Literal["unambiguous", "ambiguous"]:
    """Classify *collision* as safe to auto-resolve or needing a human.

    ``unambiguous`` ONLY when exactly one page (the :func:`canonical_page`)
    is substantive and every OTHER page in the group adds nothing:

    - its normalized body is empty, or is a substring of the canonical
      page's normalized body, AND
    - its frontmatter carries no key with a value absent from the
      canonical's, ignoring identity/provenance keys
      (:data:`_IGNORED_FRONTMATTER_KEYS`).

    Everything else is ``ambiguous`` — two or more pages with distinct
    content, a group whose resolved type is ``None`` (an untyped page
    cannot be confidently disambiguated the way a typed one can — mirrors
    AC1's escalate-on-unknown-type posture), a page whose frontmatter could
    not be re-read (issue athenaeum#1170 code review — see
    :func:`_page_frontmatter`'s docstring: unreadable implies uncompared
    implies never safely absorbable, checked for BOTH the canonical page
    and every other page in the group), or any group this function cannot
    confidently reduce. Erring toward ``ambiguous`` is deliberate: a false
    "ambiguous" costs a human glance; a false "unambiguous" destroys
    content — and a page whose content could not actually be compared is
    the sharpest form of "cannot confidently reduce".
    """
    if collision.type is None:
        return "ambiguous"
    if len(collision.pages) < 2:
        # Defensive — scan_name_collisions never returns a singleton group.
        return "ambiguous"

    canonical = canonical_page(collision)
    canonical_norm = _normalize_body(canonical.body)
    canonical_meta = _page_frontmatter(canonical)
    if canonical_meta is None:
        return "ambiguous"

    for other in collision.pages:
        if other.path == canonical.path:
            continue
        other_norm = _normalize_body(other.body)
        if other_norm and other_norm not in canonical_norm:
            return "ambiguous"
        other_meta = _page_frontmatter(other)
        if other_meta is None:
            return "ambiguous"
        for key, value in other_meta.items():
            if key in _IGNORED_FRONTMATTER_KEYS:
                continue
            if key not in canonical_meta or canonical_meta[key] != value:
                return "ambiguous"
    return "unambiguous"


def _shared_identity_keys(collision: NameCollision) -> tuple[str, ...]:
    """Registered identity handle keys on which EVERY page of the group agrees.

    A list-valued key agrees when the pages have at least one entry in common.
    Nothing is returned when two pages hold wholly different values for any
    identity key: then identity IS in question. A shared value only says identity
    is not in question: it does not hide any other difference, and a differing
    value still makes the group ambiguous through :func:`classify_collision`'s
    field comparison (athenaeum#4153).
    """
    metas = [_page_frontmatter(page) for page in collision.pages]
    if any(meta is None for meta in metas):
        return ()
    handles = [collect_handles(meta) for meta in metas if meta is not None]
    shared = []
    for key in identity_handle_keys(collision.type):
        values = [set(listed(h.get(key))) for h in handles]
        held = [v for v in values if v]
        if any(a.isdisjoint(b) for a in held for b in held):
            return ()
        if len(held) == len(values) and set.intersection(*values):
            shared.append(key)
    return tuple(shared)


def _verdict_for(
    store: storage.StorageFacade,
    collision: NameCollision,
    canonical: CollisionPage,
    draft: _MergedDraft,
    *,
    location: str | None,
) -> Literal["unambiguous", "ambiguous"]:
    """:func:`classify_collision`, forced ``ambiguous`` whenever applying it
    unattended would be wrong: the fold target is not the canonical page's own
    file, or the draft leaves a field value out (athenaeum#4152)."""
    verdict = classify_collision(collision)
    if verdict == "unambiguous" and not _fold_target_matches_canonical(
        store, canonical, location=location
    ):
        log.warning(
            "name-collision-fold-target-mismatch name=%r canonical=%s — "
            "canonical page's filename does not match the fold "
            "machinery's derived target (slugify(name).md); forcing "
            "ambiguous so this is queued for a human instead of "
            "auto-merged incorrectly",
            collision.name,
            canonical.path.name,
        )
        return "ambiguous"
    if draft.dropped:
        return "ambiguous"
    return verdict


def _collision_pages_still_live(collision: NameCollision) -> bool:
    """True iff every page in *collision* still exists on disk.

    Issue athenaeum#2072: :func:`scan_name_collisions` takes a single
    snapshot of the wiki at the START of a run. By the time the write loop
    in :func:`resolve_name_collisions` reaches a given collision, an
    EARLIER iteration of that same loop (an unambiguous auto-merge) — or
    any other writer sharing the run lock — may already have deleted,
    renamed, or folded away one of this collision's pages. Writing a merge
    proposal naming a source that no longer exists at that path is exactly
    the stale-proposal class
    :func:`athenaeum.pending_merges.revalidate_pending_merges` retires
    after the fact; this check closes the scan-to-write window so the
    proposal is never queued in the first place.

    Deliberately an existence check only (``Path.is_file()``, no read) —
    not a tombstone re-check. A page already folded by an EARLIER
    iteration still exists on disk (issue athenaeum#716 never deletes), so
    re-reading its frontmatter here would cost an extra read per source on
    every collision, including the common case where nothing raced at
    all. ``classify_collision``'s own re-read of each source already
    degrades to ``ambiguous`` (fail-safe, never auto-merges) when a source
    cannot be read, and :func:`scan_name_collisions` itself never groups a
    tombstone into a collision in the first place — the only gap this
    closes is the page vanishing from disk entirely between scan and
    write.
    """
    return all(local.probe(page.path).is_file for page in collision.pages)


def _fold_target_matches_canonical(
    store: storage.StorageFacade, canonical: CollisionPage, *, location: str | None = None
) -> bool:
    """Backstop check: does the fold TARGET :func:`resolve_name_collisions`
    is about to pass actually resolve to the canonical page's own file
    (issue athenaeum#1170 safety guard)?

    This is defense-in-depth, not the primary mechanism. The primary fix
    (issue athenaeum#1170 code review) is that :func:`resolve_name_collisions`
    passes the canonical page's own FILENAME STEM as ``merge_target_name`` to
    :func:`~athenaeum.pending_merges.write_pending_merge` / ``resolve_merge``
    — never its ``name:`` frontmatter value. ``slugify`` is idempotent on an
    already-slugified stem (``slugify("47f5ac89-john-sechrest") ==
    "47f5ac89-john-sechrest"``, same for a bare-slug ``"acme"`` stem), so
    ``wiki_root / f"{slugify(stem)}.md"`` — the bare-slug path
    :func:`athenaeum.pending_merges.classify_write_kind` / ``resolve_merge``
    try FIRST when deriving the fold target (issue athenaeum#1642 widened
    that derivation to also resolve a ``<uid>-<slug>.md`` page by its own
    ``uid:``; see :func:`athenaeum.pending_merges.resolve_target_page`, which
    both sides now share — the bare-slug branch below is unaffected) —
    resolves to the canonical page's own file
    for BOTH wiki-page-convention shapes: a bare-slug ``compiled`` page (the
    convention :mod:`athenaeum.wiki_dedupe` / this reused fold machinery was
    originally built for) and an entity-template page minted via the create
    path, whose filename is ``<uid>-<slug>.md`` (see
    :attr:`athenaeum.models.WikiEntity.filename`) — the shape EVERY
    tier-3-created page actually uses, and therefore the realistic case this
    detector must handle, not the exception. The canonical page's
    human-readable ``name:`` is preserved on disk regardless: it lives in
    ``draft_merged_body`` (the canonical's own full raw text, frontmatter
    included), not in the slug used to find the file.

    This function now only catches the residual case the stem-based fix does
    NOT cover: a canonical page whose FILENAME STEM is itself not already a
    valid slug (mixed case, spaces, punctuation ``slugify`` would rewrite —
    e.g. a hand-authored file that never went through the create path's
    filename convention at all). For such a page, ``slugify(stem) != stem``,
    so the derived fold target still would not resolve to the canonical
    page's own file, and :func:`resolve_name_collisions` forces the
    collision to ``ambiguous`` (queued for a human, never auto-merged)
    rather than risk :func:`~athenaeum.pending_merges.write_pending_merge`'s
    ``write_kind=None`` deriving ``create-merged`` and minting a spurious
    near-duplicate page at the wrong path.
    """
    wiki_dir = store.directory("wiki", location=location)
    try:
        target_path = wiki_dir / f"{slugify(canonical.path.stem)}.md"
        return same_file(target_path, canonical.path)
    except (OSError, TypeError):
        return False


def _find_open_merge_id(merges_path: Path, sources: list[str], target_name: str) -> str | None:
    """Find the unresolved :class:`~athenaeum.pending_merges.PendingMerge` id
    matching *sources* + *target_name* (issue athenaeum#1170 AC3).

    Deliberately re-reads and matches by value instead of reaching into
    :mod:`athenaeum.pending_merges`'s private ``_make_id`` from this module —
    :func:`write_pending_merge` already computed and stored that id; this
    just looks it back up the same way any other reader of the sidecar
    would. Returns ``None`` when no UNRESOLVED block matches (either nothing
    was ever written for this pair, or a prior run's block was already
    resolved by a human) — the caller must not attempt to re-approve an
    already-resolved block.
    """
    wanted_sources = sorted(sources)
    for pm in parse_pending_merges(merges_path):
        if (
            not pm.resolved
            and pm.merge_target_name == target_name
            and sorted(pm.sources) == wanted_sources
        ):
            return pm.id
    return None


def _content_comparator_confidence(
    canonical: CollisionPage,
    others: tuple[CollisionPage, ...],
    *,
    client: "LLMBackend | None",
    config: dict[str, Any] | None,
) -> tuple[float, list[CompareOutcome]]:
    """Real confidence that *canonical* and every other page in a collision
    genuinely carry the SAME content — issue athenaeum#2364.

    Compares *canonical* against each page in *others* via the existing
    five-verdict comparator (:func:`athenaeum.comparator.compare_pages`,
    issue athenaeum#715), content rather than name. ``1.0`` ONLY when every
    pair settles as :data:`~athenaeum.comparator.VERDICT_DUPLICATE` (Gate 2
    judged the bodies truly equivalent, not merely similarly named) — the
    exact, narrow equality this module's write path mandates (see
    :func:`resolve_name_collisions`'s own docstring for why a fudge like
    ``>= 0.99`` is refused). Anything else — a settled non-duplicate verdict
    (``distinct``/``contradiction``/``specialization``/``underdetermined``)
    OR a pair the comparator cannot settle at all (``client=None``, a
    transient Gate-2 failure, an unreadable page) — returns ``0.0``: sharing
    only a ``name:`` key is never, by itself, evidence of identity.

    :mod:`athenaeum.comparator`'s own module docstring is explicit that it
    never emits a numeric confidence ("No confidence thresholds, anywhere")
    — the binary collapse here (``duplicate`` -> ``1.0``, every other
    verdict -> ``0.0``) is THIS module's own mapping from a verdict to the
    one scalar :func:`~athenaeum.pending_merges.write_pending_merge`'s
    mandatory ``confidence`` field needs, not a reintroduction of a scalar
    into the comparator's own decision logic.

    Returns the confidence plus every :class:`~athenaeum.comparator.CompareOutcome`
    computed along the way (empty once a non-duplicate pair short-circuits
    the rest), so a caller can ledger or log them without a second
    comparison.
    """
    try:
        canonical_page_cmp = page_from_path(canonical.path)
    except (OSError, UnicodeDecodeError):
        return 0.0, []
    outcomes: list[CompareOutcome] = []
    for other in others:
        if other.path == canonical.path:
            continue
        try:
            other_page_cmp = page_from_path(other.path)
        except (OSError, UnicodeDecodeError):
            return 0.0, outcomes
        outcome = compare_pages(canonical_page_cmp, other_page_cmp, client=client, config=config)
        outcomes.append(outcome)
        if outcome.verdict != VERDICT_DUPLICATE:
            return 0.0, outcomes
    return 1.0, outcomes


def resolve_name_collisions(
    store: storage.StorageFacade,
    *,
    auto_merge: bool,
    dry_run: bool,
    client: "LLMBackend | None" = None,
    config: dict[str, Any] | None = None,
    audit_client: Any = None,
    audit_model: str = "",
    audit_counters: "AuditOnTouchCounters | None" = None,
    audit_freshness_hours: float | None = None,
    audit_now: "Callable[[], datetime] | None" = None,
    location: str | None = None,
    should_stop: Callable[[], bool] | None = None,
    only_unambiguous: bool = False,
) -> dict[str, int]:
    """Scan, propose, and (when enabled) auto-resolve name collisions.

    *only_unambiguous* limits the pass to collisions classified
    ``unambiguous``: an ambiguous one is counted and left for a later full
    pass, with nothing written for it. The librarian uses it, with
    *auto_merge*, to fold exact and empty duplicates before it compiles, so
    the compile never writes into a page the fold is about to remove.

    *should_stop* is asked before each collision is proposed (a proposal can
    audit every page it names). Once it returns true the loop ends; the
    collisions not reached are counted as ``not_reached``, left out of
    ``queued``, and found again by the next scan.

    ``client`` / ``config`` (issue athenaeum#2364, both keyword-only,
    ``None`` default): wired into :func:`_content_comparator_confidence`
    below, which replaces the hard-coded ``confidence=1.0`` every
    :func:`~athenaeum.pending_merges.write_pending_merge` call used to pass
    — including for a collision this function's OWN ``classify_collision``
    already called ``ambiguous`` — with a REAL score from the five-verdict
    comparator (:mod:`athenaeum.comparator`, issue athenaeum#715), judging
    page CONTENT rather than the shared ``name:`` that got the pair into
    this scan in the first place. ``client=None`` (every caller before this
    issue, and every caller that does not pass one) degrades exactly like
    every other Gate-2-unavailable call site in this codebase: Gate 2
    reports "no verdict" for every pair, so the computed confidence is
    ``0.0`` (never a fabricated ``1.0``) and nothing new auto-applies —
    byte-identical to pre-athenaeum#2364 behaviour for the write-queue path
    (see below for the ONE exception: the stored confidence number itself).

    A collision's confidence is **exactly** ``1.0`` only when the
    comparator settles EVERY other page in the group as
    :data:`~athenaeum.comparator.VERDICT_DUPLICATE` against the canonical
    page — true content equivalence, not a similarity score crossing a
    threshold (:mod:`athenaeum.comparator` never emits a scalar at all, so
    there is no threshold to fudge; see
    :func:`_content_comparator_confidence`'s own docstring). When that
    confidence is ``1.0`` AND
    :func:`athenaeum.merge_settings.resolve_reversible_verdict_auto_apply_enabled`
    is true (``librarian.reversible_verdict_auto_apply_enabled`` — the SAME
    operator opt-in :mod:`athenaeum.auto_apply` gates its own reversible
    fold-on-duplicate apply with), the pair is folded immediately via
    :func:`~athenaeum.merge_resolution.resolve_merge` with
    ``auto_applied=True`` — the identical non-human-approved marker (issue
    athenaeum#602) both :mod:`athenaeum.auto_apply` and this function's own
    pre-existing ``unambiguous``/*auto_merge* branch already use — so the
    proposal :func:`~athenaeum.pending_merges.write_pending_merge` just
    wrote is immediately resolved (withdrawn from the unresolved queue)
    rather than left for a human. This is a SEPARATE auto-apply path from
    the pre-existing deterministic ``unambiguous``/*auto_merge* one below:
    a collision ``classify_collision`` calls ``ambiguous`` (distinct
    bodies/frontmatter by that function's stricter, no-LLM rule) can still
    auto-apply here if the comparator's own content judgement settles it as
    a true duplicate — and conversely a collision already auto-merged by
    the deterministic path is never re-processed by this one (checked via
    ``merged_this_collision`` below) to avoid writing or resolving the same
    pair twice. Bypasses :mod:`athenaeum.auto_apply`'s own
    ``enact_verdict_effect``/verdict-ledger-freshness machinery
    deliberately: that machinery exists to protect a CONTINUOUSLY
    re-scanned, memoized comparator pass (:mod:`athenaeum.wiki_dedupe`)
    against auto-applying a since-gone-stale verdict; this scan computes
    its verdict FRESH, from scratch, every single run, with no memoization
    at all, so there is no staleness case for that machinery to guard
    against, and reaching for it would add a :class:`~athenaeum.storage.runlock.RunLock`
    + verdict-ledger dependency this deterministic scan has never needed.
    See the PR description for this issue for the exact rationale
    recorded at implementation time.

    ``audit_client`` / ``audit_model`` / ``audit_counters`` /
    ``audit_freshness_hours`` / ``audit_now`` (issue athenaeum#1627): forwarded
    verbatim to every :func:`~athenaeum.pending_merges.write_pending_merge`
    call below, which re-audits each page in a collision group BEFORE
    writing that group's proposal — filling any determinable empty
    ``valid_from``/``valid_until``/``claimed_scope`` so the separator-
    dimension comparator has something to read (issue athenaeum#1244).
    ``audit_counters=None`` (every pre-athenaeum#1627 caller, and *dry_run*
    regardless of what is passed — that path never reaches
    ``write_pending_merge`` at all) disables the hook entirely.

    Issue athenaeum#1170 AC3-AC6, entirely via the EXISTING decision-queue and
    fold machinery in :mod:`athenaeum.merge_resolution` — this function writes
    no new merge/fold logic of its own:

    - For EVERY collision (ambiguous and unambiguous alike),
      :func:`~athenaeum.pending_merges.write_pending_merge` appends one
      proposal block naming the :func:`canonical_page`'s own FILENAME STEM
      (not its ``name:`` frontmatter value — see
      :func:`_fold_target_matches_canonical`'s docstring for why) as the
      merge target, and every page in the group as a source, with
      ``write_kind=None`` so the derived classification
      (``fold-into-existing`` — the canonical page's own file already
      exists at that stem) is trusted rather than asserted (issue athenaeum#748).
      That function is already idempotent on the source-set + target-name
      id, so re-running this scan over an unchanged corpus never appends a
      duplicate block (AC3). The canonical page's human-readable name is
      never lost, on disk OR in the decision queue: ``draft_merged_body``
      carries its full raw text (frontmatter included), so the ``name:``
      on disk is unaffected by what the proposal calls the target, and
      ``display_name`` (issue athenaeum#1170 code review) carries that same
      human name so :func:`athenaeum.decisions.merge_to_rich`'s
      reviewer-facing question shows it instead of the filename stem.
    - **Ambiguous** collisions stop there — the unresolved block is
      surfaced through :func:`athenaeum.decisions.list_pending_decisions`
      (which already reads every unresolved ``_pending_merges.md`` block),
      i.e. the unified decision queue, with no new queue plumbing (AC5).
    - **Unambiguous** collisions, only when *auto_merge* is true and not
      *dry_run*, are resolved immediately via
      :func:`~athenaeum.merge_resolution.resolve_merge` with
      ``auto_applied=True`` — the non-human-approve marker
      (issue athenaeum#602). This dispatches to
      ``resolve_merge``'s ``fold-into-existing`` write path, which performs
      the provenance-snapshot commit then the fold commit (AC4, git-
      reversible by construction), unions the absorbed slugs into the
      canonical page's ``aliases:`` (AC6), and deletes the folded-away
      source pages via ``git rm`` — which is exactly why re-scanning after a
      successful auto-merge finds no collision at all: the source pages are
      gone, so idempotency (AC3) holds trivially on the next run.

    *dry_run* short-circuits before any write: only :func:`scan_name_collisions`
    and :func:`classify_collision` run, so a dry-run reports accurate counts
    without touching ``_pending_merges.md`` or merging anything.

    Concurrency (issue athenaeum#947 AC3, extended by athenaeum#1170): this
    function's approve path reaches
    :func:`athenaeum.merge_resolution._apply_fold_into_existing`, whose own
    docstring's concurrency contract now also names this caller — see that
    docstring for why the run lock covers it. In production this function is
    only ever called from :func:`athenaeum.librarian._run_name_collision_phase`,
    which — like :func:`athenaeum.librarian._run_wiki_dedup_phase` — is only
    reached from a non-``--dry-run`` :func:`athenaeum.librarian.run`, itself
    only invoked (for a real, mutating run) after
    :func:`athenaeum._cli_shared._acquire_or_exit` has taken the single-
    machine run lock (see :func:`athenaeum._cmd_run.cmd_run`).

    Returns a dict with ``collisions``, ``unambiguous``, ``ambiguous``,
    ``merged``, ``vanished`` (issue athenaeum#2072 — collisions skipped because
    a page vanished between scan and write; see
    :func:`_collision_pages_still_live`), and ``queued`` counts (``queued``
    = collisions whose proposal is still sitting unresolved in the
    pending-merges sidecar after this call — every ambiguous collision,
    plus any unambiguous collision not auto-merged this run, MINUS any
    vanished collision, which was never written at all).
    """
    wiki_path = store.directory("wiki", location=location)
    collisions = scan_name_collisions(store, location=location)
    unambiguous = 0
    ambiguous = 0
    merged = 0
    ruled_out = 0
    edited_left = 0

    # Issue athenaeum#2514 AC1: the third proposer now consults the same
    # prior-ruling record the qualified-name scan
    # (:func:`athenaeum.name_structure.propose_qualified_name_merges`) and
    # the wiki-dedupe pair loop (:func:`athenaeum.wiki_dedupe.dedupe_wiki_pages`)
    # already do. Before this, a pair a human rejected through this scan's
    # own proposal was re-proposed by it the very next night -- one pair had
    # been re-minted nightly for 19 consecutive nights. Loaded ONCE per run
    # (the sidecar + its archive are parsed once, not once per collision)
    # and consulted BEFORE any write, so a ruled-on group costs no
    # ``write_pending_merge`` call, no audit-on-touch re-audit of its pages
    # and no comparator confidence computation.
    rulings = load_prior_rulings(store, location=location)
    cooldown_days = resolve_rejected_merge_cooldown_days(config)

    if dry_run:
        for collision in collisions:
            canonical = canonical_page(collision)
            if (
                match_rulings(
                    rulings,
                    [str(page.path) for page in collision.pages],
                    cooldown_days=cooldown_days,
                ).in_force
                is not None
            ):
                ruled_out += 1
                continue
            verdict = _verdict_for(
                store,
                collision,
                canonical,
                _merged_draft(collision, canonical, config),
                location=location,
            )
            if verdict == "unambiguous":
                unambiguous += 1
            else:
                ambiguous += 1
        return {
            "collisions": len(collisions),
            "unambiguous": unambiguous,
            "ambiguous": ambiguous,
            "merged": 0,
            "ruled_out": ruled_out,
            "queued": len(collisions) - ruled_out,
        }

    merges_path = wiki_path / "_pending_merges.md"
    vanished = 0
    not_reached = 0
    for position, collision in enumerate(collisions):
        if should_stop is not None and should_stop():
            not_reached = len(collisions) - position
            break
        if not _collision_pages_still_live(collision):
            # Issue athenaeum#2072: a page this collision named at scan
            # time vanished (deleted/renamed) or was folded/tombstoned by
            # an earlier iteration of THIS SAME loop before this iteration
            # ran. Never write a proposal naming a source that is no
            # longer live — see `_collision_pages_still_live`'s docstring.
            vanished += 1
            log.info(
                "name-collision-scan-skip-vanished name=%r — a page vanished "
                "between scan and write; skipping this run (will be "
                "re-scanned and re-evaluated on the next run)",
                collision.name,
            )
            continue
        canonical = canonical_page(collision)
        sources = [str(page.path) for page in collision.pages]
        # Issue athenaeum#2514 AC1: a group a human already ruled on (or one
        # a `merges revalidate --apply` sweep archived, AC2) is not
        # re-proposed. Placed before `classify_collision` and before the
        # comparator confidence below so a settled group costs nothing.
        matched = match_rulings(rulings, sources, cooldown_days=cooldown_days)
        if matched.in_force is not None:
            ruled_out += 1
            log.info(
                "name-collision-scan-skip-ruled-out name=%r canonical=%s — %s",
                collision.name,
                canonical.path.name,
                matched.in_force.describe(),
            )
            continue
        # Issue athenaeum#4152: the draft is the union of every page's fields,
        # canonical page first. Anything it cannot carry is named, by field
        # name only, so approving never removes a value nobody was told about.
        draft = _merged_draft(collision, canonical, config)
        verdict = _verdict_for(store, collision, canonical, draft, location=location)
        if only_unambiguous and verdict != "unambiguous":
            ambiguous += 1
            continue
        type_note = f" (type: {collision.type})" if collision.type else " (type: unknown)"
        rationale = (
            f"{NAME_COLLISION_RATIONALE_PREFIX}: {len(collision.pages)} pages "
            f"share the name {collision.name!r}{type_note}; classified {verdict} "
            f"(canonical: {canonical.path.name})."
        )
        shared_keys = _shared_identity_keys(collision)
        if shared_keys and verdict == "ambiguous":
            rationale += (
                f" The pages share the registered key(s) {', '.join(shared_keys)}, "
                "so identity is not in question."
            )
        if draft.conflicts:
            rationale += (
                " Conflicting fields (the draft keeps the canonical page's value, "
                f"or the first one held): {', '.join(draft.conflicts)}."
            )
        if draft.dropped:
            rationale += f" {DROPPED_FIELDS_MARKER} {json.dumps(list(draft.dropped))}."
        rationale += digest_sentence(draft.text)
        if matched.expired is not None:
            # Issue athenaeum#2514 AC1: the cooldown lapsed (or a source page
            # changed since the archive), so this is a fresh question -- but
            # the reviewer should see the earlier answer, same as the other
            # two proposers already show it.
            rationale += (
                f" Earlier ruling on this group ({matched.expired.merge_id}): "
                f"{matched.expired.describe()}; it no longer binds this scan."
            )
        # Issue athenaeum#1620: deliberately unscreened by T1. `verdict`
        # above is name IDENTITY — two-plus pages literally sharing a
        # `name:` value (see `scan_name_collisions` above) — a deterministic
        # equality check that reads no model output. Issue athenaeum#2364 adds
        # a SEPARATE, OPTIONAL content-comparator score below (`confidence`)
        # that CAN take an LLM client, but that client only ever feeds the
        # comparator's own Gate 2, never T1 — routing THIS proposal through a
        # T1 reasoning screen on top would still mean threading a second,
        # independent client (plus usage/provider/authority
        # manifest/spend-ceiling participation) into a writer that never
        # needed one for its OWN (name-identity) evidence — an architecture
        # change, not a fix. Recorded here so the gap is attributable rather
        # than silent (AC3).
        get_t1_census().record_unscreened(T1_UNSCREENED_NAME_COLLISION)
        # Issue athenaeum#2364: the REAL content-comparator score, replacing
        # the hard-coded `confidence=1.0` this call used to pass for every
        # collision — ambiguous ones included. See
        # `_content_comparator_confidence`'s docstring for the exact-1.0
        # mapping.
        confidence, _ = _content_comparator_confidence(
            canonical, collision.pages, client=client, config=config
        )
        write_pending_merge(
            merges_path,
            audit=audit_on_touch,
            withhold=merge_texts,
            merge_target_name=canonical.path.stem,
            # Issue athenaeum#1170 code review: display_name carries the
            # canonical page's actual human-readable name -- the decision
            # queue's phrased question (athenaeum.decisions.merge_to_rich)
            # reads this in preference to merge_target_name, so a reviewer
            # never sees the filename stem as the "question".
            display_name=canonical.name,
            sources=sources,
            rationale=rationale,
            draft_merged_body=draft.text,
            confidence=confidence,
            write_kind=None,
            audit_client=audit_client,
            audit_model=audit_model,
            audit_counters=audit_counters,
            audit_freshness_hours=audit_freshness_hours,
            audit_now=audit_now,
            store=store,
            location=location,
            # A proposal queued by an earlier run under the same id must not
            # keep a stale draft (athenaeum#4152).
            replace_open=True,
        )
        # Issue athenaeum#4153: one open item per group. Retire what this
        # proposal covers, before either auto-merge branch resolves it.
        current_id = _find_open_merge_id(merges_path, sources, canonical.path.stem)
        if current_id is not None:
            supersede_pending_merges(merges_path, current_id, store=store, location=location)
        # A draft somebody edited is theirs: never rewritten, never applied here.
        edited = any(
            pm.id == current_id and not pm.resolved and draft_was_edited(pm)
            for pm in parse_pending_merges(merges_path)
        )
        if edited:
            edited_left += 1
            log.warning(
                "name-collision-draft-edited name=%r id=%s — the queued draft was "
                "edited; left as it is and not applied",
                collision.name,
                current_id,
            )
        merged_this_collision = False
        if verdict == "unambiguous":
            unambiguous += 1
            if auto_merge and not edited:
                merge_id = _find_open_merge_id(merges_path, sources, canonical.path.stem)
                if merge_id is not None:
                    result = resolve_merge(
                        merges_path,
                        merge_id,
                        "approve",
                        note="athenaeum#1170 nightly name-collision auto-merge",
                        store=store,
                        location=location,
                        auto_applied=True,
                        # Issue athenaeum#2546 review finding: `sources` may
                        # carry more than two pages (a name collision among
                        # 3+ pages), so this checks every pair.
                        rejection_cooldown_lapsed=all_pairs_rejection_lapsed(
                            store,
                            [Path(s).name for s in sources],
                            cooldown_days=cooldown_days,
                            location=location,
                        ),
                    )
                    if result.get("ok"):
                        merged += 1
                        merged_this_collision = True
                        log.info(
                            "name-collision-auto-merged name=%r canonical=%s sources=%s",
                            collision.name,
                            canonical.path.name,
                            sources,
                        )
                    else:
                        log.warning(
                            "name-collision-auto-merge-failed name=%r error=%s",
                            collision.name,
                            result.get("error_code"),
                        )
                else:
                    # Issue athenaeum#1170 code review: fails safe (the
                    # collision is simply left queued, same as any other
                    # unresolved proposal), but a mismatch here means the
                    # block this iteration just wrote via write_pending_merge
                    # cannot be found by value -- e.g. a future edit to id
                    # computation or merge_target_name round-tripping broke
                    # the match. That should never be silent.
                    log.warning(
                        "name-collision-auto-merge-block-not-found name=%r "
                        "canonical=%s sources=%s — proposal was written but "
                        "could not be re-found by value; left queued",
                        collision.name,
                        canonical.path.name,
                        sources,
                    )
        else:
            ambiguous += 1

        # Issue athenaeum#2364: a SEPARATE auto-apply path from the
        # deterministic one above — gated on the content comparator's own
        # real score being EXACTLY 1.0 (every other page in the group
        # settled `duplicate` against the canonical page) and on the
        # operator's `librarian.reversible_verdict_auto_apply_enabled`
        # opt-in (the same flag :mod:`athenaeum.auto_apply` gates its own
        # reversible fold-on-duplicate apply with). Checked independently of
        # `verdict` — a collision `classify_collision` called `ambiguous`
        # can still land here if the comparator settles it as a true
        # content duplicate — but skipped entirely when the deterministic
        # branch above already resolved this exact pair, so the same pair
        # is never resolved twice.
        if (
            not merged_this_collision
            and confidence == 1.0
            # Never apply unattended a draft that leaves a field value out.
            and not draft.dropped
            and not edited
            # Same backstop as the deterministic branch (athenaeum#1170):
            # otherwise the approval derives a create and mints a duplicate
            # page. The pair stays queued (athenaeum#4047).
            and _fold_target_matches_canonical(store, canonical, location=location)
            and resolve_reversible_verdict_auto_apply_enabled(config)
        ):
            merge_id = _find_open_merge_id(merges_path, sources, canonical.path.stem)
            if merge_id is not None:
                result = resolve_merge(
                    merges_path,
                    merge_id,
                    "approve",
                    note=(
                        "athenaeum#2364 content-comparator auto-apply: every "
                        "other page in this group scored a real 1.0 duplicate "
                        "verdict against the canonical page "
                        "(librarian.reversible_verdict_auto_apply_enabled)."
                    ),
                    store=store,
                    location=location,
                    auto_applied=True,
                    rejection_cooldown_lapsed=all_pairs_rejection_lapsed(
                        store,
                        [Path(s).name for s in sources],
                        cooldown_days=cooldown_days,
                        location=location,
                    ),
                )
                if result.get("ok"):
                    merged += 1
                    log.info(
                        "name-collision-content-auto-applied name=%r canonical=%s "
                        "sources=%s",
                        collision.name,
                        canonical.path.name,
                        sources,
                    )
                else:
                    log.warning(
                        "name-collision-content-auto-apply-failed name=%r error=%s",
                        collision.name,
                        result.get("error_code"),
                    )
            else:
                log.warning(
                    "name-collision-content-auto-apply-block-not-found name=%r "
                    "canonical=%s sources=%s — proposal was written but could "
                    "not be re-found by value; left queued",
                    collision.name,
                    canonical.path.name,
                    sources,
                )

    return {
        "collisions": len(collisions),
        "unambiguous": unambiguous,
        "ambiguous": ambiguous,
        "merged": merged,
        "vanished": vanished,
        "ruled_out": ruled_out,
        "queued": len(collisions) - merged - vanished - ruled_out - not_reached,
        **({"edited_left": edited_left} if edited_left else {}),
        **({"not_reached": not_reached} if not_reached else {}),
    }


#: Rationale of a pair found for a page that was created without a name comparison.
_UNCOMPARED_RATIONALE_PREFIX = "athenaeum#4190 late duplicate-name check"


def queue_uncompared_names(
    store: storage.StorageFacade,
    *,
    embedder: Callable[[list[str]], Any],
    config: dict[str, Any] | None = None,
    location: str | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, int]:
    """Compare each page created while names could not be compared (athenaeum#4190).

    The closest near name of the same type is queued for a person as a proposed
    merge; nothing is merged here and no model is asked. A page stays on the
    list until the embedder answers for it.
    """
    from athenaeum.entity_resolution import (
        NoMatch,
        SubjectPage,
        normalize_name,
        resolve_same_subject,
    )

    waiting = load_uncompared_names(store, location)
    if not waiting:
        return {}
    pages: list[CollisionPage] = []
    scan_name_collisions(store, location=location, into=pages)
    rulings = load_prior_rulings(store, location=location)
    cooldown_days = resolve_rejected_merge_cooldown_days(config)
    done: list[str] = []
    queued = 0
    # Two new pages close to each other are one proposal, not one each way.
    queued_pairs: set[frozenset[str]] = set()
    for uid in list(waiting):
        if should_stop is not None and should_stop():
            break
        new = next((p for p in pages if p.uid == uid), None)
        if new is None:
            done.append(uid)
            continue
        others = {
            p.path: p
            for p in pages
            if p.type == new.type
            and p.path != new.path
            # The exact-name scan already covers an identical name.
            and p.name.strip().lower() != new.name.strip().lower()
        }
        near: list[tuple[SubjectPage, float]] = []

        def closest(_candidate: SubjectPage, top: Any) -> NoMatch:
            near.extend(top[:1])
            return NoMatch()

        if others:
            names = [new.name, *(p.name for p in others.values())]
            if embedder([normalize_name(n) for n in names]) is None:
                break
            resolve_same_subject(
                new.name,
                [SubjectPage(name=p.name, path=path) for path, p in others.items()],
                embedder=embedder,
                confirm=closest,
                config=config,
            )
        for subject, score in near:
            found = others[subject.path]  # type: ignore[index]
            merges_path = new.path.parent / "_pending_merges.md"
            sources = [str(found.path), str(new.path)]
            if match_rulings(rulings, sources, cooldown_days=cooldown_days).in_force:
                continue
            if frozenset(sources) in queued_pairs:
                continue
            queued_pairs.add(frozenset(sources))
            pair = NameCollision(name=found.name, type=new.type, pages=(found, new))
            draft = _merged_draft(pair, found, config)
            rationale = (
                f"{_UNCOMPARED_RATIONALE_PREFIX}: {new.name!r} was created while "
                f"names could not be compared, and is close to {found.name!r}."
            )
            if draft.dropped:
                rationale += f" {DROPPED_FIELDS_MARKER} {json.dumps(list(draft.dropped))}."
            write_pending_merge(
                merges_path,
                audit=audit_on_touch,
                withhold=merge_texts,
                merge_target_name=found.path.stem,
                display_name=found.name,
                sources=sources,
                rationale=rationale + digest_sentence(draft.text),
                draft_merged_body=draft.text,
                confidence=score,
                write_kind=None,
                store=store,
                location=location,
            )
            queued += 1
        done.append(uid)
    if done:
        for uid in done:
            waiting.pop(uid, None)
        write_uncompared_names(store, waiting, location)
    return {"compared": len(done), "queued": queued, "waiting": len(waiting)}
