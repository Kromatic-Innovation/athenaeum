# SPDX-License-Identifier: Apache-2.0
"""Shape mining over the verdict ledger (issue athenaeum#719, Plan step 1).

The self-tuning loop's first signal source: **underdetermined** verdicts
are a decided, memoized outcome (:mod:`athenaeum.comparator`'s
``missing``-naming branch) that means "the comparator could not resolve a
required separator dimension." A single underdetermined pair is normal
— claims routinely differ on an axis nobody declared yet. A *recurring*
shape — the SAME typed combination of missing dimensions, memory class, and
scope pattern, across many distinct pairs — is the signature the issue's
Motivation names: a missing axis the operator has not noticed by hand.

**Typed clustering only (AC2).** A shape key is a tuple of already-typed,
already-declared fields: the verdict type (always ``underdetermined`` for
this source), the sorted tuple of missing dimension names, the two sides'
``memory_class`` coordinates (sorted), and the two sides' ``scope``
coordinates (sorted). Nothing here reads page prose or calls an LLM; an
LLM may *summarize* a shape for a human later (:mod:`athenaeum.dimensions`'
proposal drafter, a later Plan step), but never gate this trigger — see the
AC's own text.

Layering: L4. Reads :mod:`athenaeum.verdicts` (L2) for the ledger and
:mod:`athenaeum.dimensions` (L1/L2) for the two kernel coordinate readers;
walks the wiki tree directly (like :func:`athenaeum.decision_answers._find_page_path_by_id`'s
established idiom) to resolve a pair's two ids back to frontmatter, since
neither id carries memory_class/scope itself. No config writes, no LLM
client, no mutation — this module only reads.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable

from athenaeum.corrections_settings import (
    resolve_signal_mining_threshold,
    resolve_signal_mining_window_days,
)
from athenaeum.dimensions import MEMORY_CLASS, SCOPE, coordinate_value
from athenaeum.models import parse_frontmatter
from athenaeum.storage import ANY, BackendKeyError, dir_view, local, read_file
from athenaeum.verdicts import list_by_verdict

if TYPE_CHECKING:
    from pathlib import Path

    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

#: The verdict type this module mines. Only ``underdetermined`` carries a
#: ``missing`` list naming unresolved dimensions (issue athenaeum#719 AC1);
#: the other four verdict values are out of scope for this signal source.
UNDERDETERMINED = "underdetermined"


@dataclass(frozen=True)
class ShapeKey:
    """Typed cluster key for one recurring underdetermined shape (AC2).

    Every field is already-declared, typed structure — never free text,
    never an LLM's impression of similarity. ``missing_dimensions`` and the
    two coordinate pairs are sorted so that side order never fragments one
    real shape into two keys.
    """

    verdict_type: str
    missing_dimensions: tuple[str, ...]
    memory_classes: tuple[str | None, str | None]
    scopes: tuple[str | None, str | None]


@dataclass
class MinedShape:
    """One shape that crossed (or is approaching) the recurrence trigger.

    ``example_pairs`` holds up to 3 pair keys (issue athenaeum#719's
    ratification AC: "shown against three example pairs") — the drafter
    (a later Plan step) reads no more than this module hands it.
    """

    key: ShapeKey
    count: int
    example_pairs: tuple[str, ...]
    threshold: int
    window_days: int

    @property
    def triggered(self) -> bool:
        return self.count >= self.threshold


def _parse_at(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _within_window(entry: dict[str, Any], *, now: datetime, window_days: int) -> bool:
    at = _parse_at(str(entry.get("at") or ""))
    if at is None:
        # Fail-open to INCLUDED rather than silently dropping an undated
        # entry from the mining population — an absent timestamp must never
        # look like "too old", only like "undated".
        return True
    return (now - at) <= timedelta(days=window_days)


def _meta_for_page_id(
    store: StorageFacade,
    page_id: str,
    cache: dict[str, Any],
) -> dict[str, Any] | None:
    """Resolve one comparator-side page id back to its frontmatter.

    Same reverse-lookup idiom as
    :func:`athenaeum.decision_answers._find_page_path_by_id` — walks
    the store's wiki once per *page_id* (memoized via *cache* across a single
    mining run) comparing :func:`athenaeum.verdicts.page_id_for_path`.
    Returns ``None`` on a miss (a page since moved/retired) rather than
    raising — a resolution miss just means that side contributes no
    memory_class/scope signal, not a mining failure.
    """
    if page_id in cache:
        return cache[page_id]
    # The page-id lookup is built ONCE per pass and kept in *cache*. Resolving
    # an entry used to list and sort the whole wiki for each of its two page
    # ids, which made a pass cost entries x pages. Where two pages share an id
    # the first in name order wins, as the per-id walk did.
    index = cache.get(_PAGE_INDEX_KEY)
    if index is None:
        from athenaeum.verdicts import page_id_for_path

        wiki_dir = store.directory() / "wiki"
        index = {}
        # ``hidden=True``: every ``.md`` whose own file name does not start with ``_``.
        listed = dir_view(wiki_dir).pages.list(hidden=True)
        for path in sorted(wiki_dir / entry.key.name for entry in listed):
            index.setdefault(page_id_for_path(path), path)
        cache[_PAGE_INDEX_KEY] = index
    found: dict[str, Any] | None = None
    candidate = index.get(page_id)
    if candidate is not None:
        try:
            raw = read_file(candidate)
            if raw is not None:
                meta, _ = parse_frontmatter(raw.decode("utf-8"))
                found = meta or {}
        except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
            found = None
    cache[page_id] = found
    return found


#: Key under which one mining pass keeps its page-id lookup in its meta cache.
#: Not a page id: a pair side is never empty.
_PAGE_INDEX_KEY = ""


def shape_key_for_entry(
    entry: dict[str, Any],
    *,
    store: StorageFacade,
    cache: dict[str, dict[str, Any] | None],
) -> ShapeKey:
    """Typed shape key for one underdetermined :class:`~athenaeum.verdicts.VerdictEntry` dict."""
    missing = tuple(sorted(str(m) for m in (entry.get("missing") or [])))
    pair = str(entry.get("pair") or "")
    id_a, _, id_b = pair.partition("+")
    meta_a = _meta_for_page_id(store, id_a, cache) if id_a else None
    meta_b = _meta_for_page_id(store, id_b, cache) if id_b else None
    mem_a = coordinate_value(MEMORY_CLASS, meta_a)
    mem_b = coordinate_value(MEMORY_CLASS, meta_b)
    scope_a = coordinate_value(SCOPE, meta_a)
    scope_b = coordinate_value(SCOPE, meta_b)
    memory_classes = tuple(sorted((mem_a, mem_b), key=lambda v: (v is None, v)))
    scopes = tuple(sorted((scope_a, scope_b), key=lambda v: (v is None, v)))
    return ShapeKey(
        verdict_type=UNDERDETERMINED,
        missing_dimensions=missing,
        memory_classes=memory_classes,
        scopes=scopes,
    )


#: Cache-dir file holding an unfinished mining pass (see :func:`load_mining_progress`).
PROGRESS_STATE_NAME = "signal-mining-progress.json"


def entry_id(entry: dict[str, Any]) -> str:
    """A stable name for one underdetermined verdict-ledger entry."""
    missing = ",".join(sorted(str(m) for m in (entry.get("missing") or [])))
    return f"{entry.get('pair') or ''}|{entry.get('at') or ''}|{missing}"


#: Version of the progress file's shape. A file of any other version is ignored.
PROGRESS_VERSION = 1


def _coordinate_pair(value: Any) -> tuple[str | None, str | None]:
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(item is None or isinstance(item, str) for item in value)
    ):
        raise ValueError("not a pair of coordinate values")
    return (value[0], value[1])


def load_mining_progress(cache_dir: Path | None, *, store_id: str) -> dict[str, ShapeKey]:
    """The shape keys an unfinished pass over *store_id* already worked out.

    Empty, so the pass starts again from the first entry, when there is no
    file, when it is unreadable, when it belongs to another store sharing the
    cache directory, or when ANYTHING in it is not exactly the shape this
    version writes (another version, a row of the wrong type). A half-trusted
    file would otherwise break every later pass.
    """
    try:
        found = local.state("signal_mining_progress", cache_dir=cache_dir).get()
    except (OSError, ValueError, KeyError, local.LocalRefusal):
        return {}
    value = None if found is None else found.value
    if (
        not isinstance(value, dict)
        or value.get("v") != PROGRESS_VERSION
        or value.get("store") != store_id
        or not isinstance(value.get("keys"), dict)
    ):
        return {}
    progress: dict[str, ShapeKey] = {}
    try:
        for name, row in value["keys"].items():
            if not isinstance(name, str) or not isinstance(row, list) or len(row) != 4:
                raise ValueError("not a progress row")
            verdict_type, missing, memory_classes, scopes = row
            if not isinstance(verdict_type, str) or not isinstance(missing, list):
                raise ValueError("not a progress row")
            if not all(isinstance(item, str) for item in missing):
                raise ValueError("not a progress row")
            progress[name] = ShapeKey(
                verdict_type=verdict_type,
                missing_dimensions=tuple(missing),
                memory_classes=_coordinate_pair(memory_classes),
                scopes=_coordinate_pair(scopes),
            )
    except (TypeError, ValueError):
        return {}
    return progress


def save_mining_progress(
    cache_dir: Path | None, *, store_id: str, progress: dict[str, ShapeKey]
) -> None:
    """Keep *progress* for the next pass over *store_id*; an empty one clears it."""
    payload = {
        "v": PROGRESS_VERSION,
        "store": store_id,
        "keys": {
            name: [
                key.verdict_type,
                list(key.missing_dimensions),
                list(key.memory_classes),
                list(key.scopes),
            ]
            for name, key in progress.items()
        },
    }
    local.state("signal_mining_progress", cache_dir=cache_dir).put(payload, expect=ANY)


def mine_underdetermined_shapes(
    store: StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    now: datetime | None = None,
    should_stop: Callable[[], bool] | None = None,
    progress: dict[str, ShapeKey] | None = None,
) -> list[MinedShape]:
    """AC1's detector: recurring typed shapes among the live ``underdetermined``
    verdict-ledger entries, over
    :func:`athenaeum.corrections_settings.resolve_signal_mining_window_days`.

    Pure and side-effect-free — reads the verdict ledger and the wiki tree
    (for memory_class/scope resolution), writes nothing. Returns every
    shape observed at least once, sorted most-frequent-first then by key, so
    a caller bounded by an ask/draft budget (a later Plan step) drains the
    highest-value shapes first; :attr:`MinedShape.triggered` tells the
    caller which ones actually crossed
    :func:`athenaeum.corrections_settings.resolve_signal_mining_threshold`.

    *should_stop* is asked before each ledger entry is resolved (each costs
    up to two page reads). Once it returns true the loop ends, and the shapes
    returned are counted over only the entries reached: a caller that passes
    it must discard the result when it stopped the loop.

    *progress* makes a pass resumable. It maps :func:`entry_id` to the shape
    key already worked out for that entry: an entry found there is not
    resolved again, and every entry resolved in this call is added to it.
    Entries are taken in :func:`entry_id` order, so a pass cut short and
    resumed with the same mapping ends with the same shapes as one that ran
    through (see :func:`load_mining_progress`).
    """
    now = now or datetime.now(timezone.utc)
    threshold = resolve_signal_mining_threshold(config)
    window_days = resolve_signal_mining_window_days(config)

    entries = [
        e
        for e in list_by_verdict(store, UNDERDETERMINED)
        if _within_window(e, now=now, window_days=window_days)
    ]

    cache: dict[str, dict[str, Any] | None] = {}
    grouped: dict[ShapeKey, list[dict[str, Any]]] = {}
    for entry in sorted(entries, key=entry_id):
        key = progress.get(entry_id(entry)) if progress is not None else None
        if key is None:
            if should_stop is not None and should_stop():
                break
            key = shape_key_for_entry(entry, store=store, cache=cache)
            if progress is not None:
                progress[entry_id(entry)] = key
        grouped.setdefault(key, []).append(entry)

    shapes: list[MinedShape] = []
    for key, rows in grouped.items():
        pairs = sorted({str(r.get("pair") or "") for r in rows})
        shapes.append(
            MinedShape(
                key=key,
                count=len(pairs),
                example_pairs=tuple(pairs[:3]),
                threshold=threshold,
                window_days=window_days,
            )
        )

    shapes.sort(
        key=lambda s: (
            -s.count,
            s.key.missing_dimensions,
            tuple(v or "" for v in s.key.memory_classes),
            tuple(v or "" for v in s.key.scopes),
        )
    )
    return shapes


def triggered_shapes(shapes: list[MinedShape]) -> list[MinedShape]:
    """The subset of *shapes* that crossed the recurrence threshold."""
    return [s for s in shapes if s.triggered]


# ---------------------------------------------------------------------------
# Decision-queue shape mining (issue athenaeum#2017 AC2/AC3) — the
# decision-queue half this epic's signal-mining child (athenaeum#719 Plan step 1)
# deliberately deferred.
# ---------------------------------------------------------------------------
#
# A recurring human RESOLUTION (ingested as a claim with provenance by
# :mod:`athenaeum.resolution_claims`, issue athenaeum#2017 AC1) is a typed shape
# exactly like a recurring underdetermined verdict is: ``(decision_type,
# verdict, dimension_name)`` is already-declared structure, never free text.
# Reusing :class:`ShapeKey`/:class:`MinedShape` themselves — rather than a
# parallel dataclass pair — is what literally lets
# :func:`athenaeum.dimension_proposals.draft_dimension_proposal` (the SAME
# drafter the verdict-ledger shapes feed) consume a decision shape with zero
# changes on that side: ``verdict_type`` carries ``"decision:<type>:<verdict>"``
# (never collides with the bare ``"underdetermined"`` verdict-ledger shapes),
# ``missing_dimensions`` carries the one axis the resolution named (or ``()``
# when none), and ``memory_classes``/``scopes`` are always ``(None, None)`` —
# a decision-queue resolution carries no page-pair coordinates to cluster on,
# only the two sides already named above.
#
# **Data model decision (Sentry PRRT_kwDOSEs9CM6qiPZL):** a VERDICT-ledger
# shape's ``example_pairs`` holds real comparator pair keys
# (``"<idA>+<idB>"``) because an underdetermined verdict IS a decided pair.
# A resolution claim has no comparator pair of its own — a
# ``dimension-proposal`` ratification or an ``audit`` call names a
# DECISION, not two compared pages — so a decision-sourced
# :class:`MinedShape`'s ``example_pairs`` holds **decision ids**, not pair
# keys. This is a deliberate, reversible choice, not an oversight: the
# drafter's own ``coord_origins_by_pair`` lookup
# (:func:`athenaeum.dimension_proposals.run_dimension_proposal_drafting`) is
# a generic ``{key: {dimension_name: answer_id}}`` map keyed by whatever
# ``shape.example_pairs`` holds — it never inspects the key's shape, so a
# decision id works as that key exactly as well as a pair key does.
# :func:`coord_origins_for_decision_shapes` is the one function that builds
# this map for decision-sourced shapes: each example decision id maps to
# ``{dimension_name: that same decision_id}`` — the decision itself IS the
# provenance for the one axis its own :class:`ShapeKey` names. Pass its
# result as ``coord_origins_by_pair`` whenever a decision-sourced shape is
# drafted, so the resulting proposal's ``coord_origins`` is non-empty and
# therefore findable by
# :func:`athenaeum.dimension_proposals.mark_proposals_stale_for_decision`
# when the backing resolution is later revoked (issue athenaeum#2017 AC5).


def _within_claim_window(record: dict[str, Any], *, now: datetime, window_days: int) -> bool:
    """Same fail-open-to-included posture as :func:`_within_window`, reading
    a resolution-claim record's ``created_at`` field instead of a verdict
    entry's ``at``."""
    at = _parse_at(str(record.get("created_at") or ""))
    if at is None:
        return True
    return (now - at) <= timedelta(days=window_days)


def decision_shape_key(record: dict[str, Any]) -> ShapeKey:
    """Typed shape key for one resolution-claim record (AC2)."""
    decision_type = str(record.get("decision_type") or "")
    verdict = str(record.get("verdict") or "")
    dimension_name = str(record.get("dimension_name") or "")
    return ShapeKey(
        verdict_type=f"decision:{decision_type}:{verdict}",
        missing_dimensions=(dimension_name,) if dimension_name else (),
        memory_classes=(None, None),
        scopes=(None, None),
    )


def mine_decision_shapes(
    store: StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> list[MinedShape]:
    """AC2's detector: recurring typed shapes among ACTIVE (non-revoked)
    resolution claims (:mod:`athenaeum.resolution_claims`, issue athenaeum#2017
    AC1), over the SAME :func:`athenaeum.corrections_settings.resolve_signal_mining_window_days`
    window :func:`mine_underdetermined_shapes` uses.

    Pure and side-effect-free. Returns :class:`MinedShape` instances —
    identical type to :func:`mine_underdetermined_shapes`'s output, so a
    caller can mine both sources and feed every triggered shape from either
    into :func:`athenaeum.dimension_proposals.run_dimension_proposal_drafting`
    without branching on which detector produced it (AC3: "mined by the same
    shape-clustering machinery ... feeding the same proposal drafter").
    """
    from athenaeum.resolution_claims import list_active_resolution_claims

    now = now or datetime.now(timezone.utc)
    threshold = resolve_signal_mining_threshold(config)
    window_days = resolve_signal_mining_window_days(config)

    claims = [
        c
        for c in list_active_resolution_claims(store)
        if _within_claim_window(c, now=now, window_days=window_days)
    ]

    grouped: dict[ShapeKey, list[dict[str, Any]]] = {}
    for claim in claims:
        key = decision_shape_key(claim)
        grouped.setdefault(key, []).append(claim)

    shapes: list[MinedShape] = []
    for key, rows in grouped.items():
        ids = sorted({str(r.get("decision_id") or "") for r in rows})
        shapes.append(
            MinedShape(
                key=key,
                count=len(ids),
                example_pairs=tuple(ids[:3]),
                threshold=threshold,
                window_days=window_days,
            )
        )

    shapes.sort(key=lambda s: (-s.count, s.key.verdict_type, s.key.missing_dimensions))
    return shapes


def coord_origins_for_decision_shapes(
    shapes: list[MinedShape],
) -> dict[str, dict[str, str]]:
    """Derive ``coord_origins_by_pair`` for decision-sourced shapes (AC3,
    Sentry PRRT_kwDOSEs9CM6qiPZL).

    See this section's module-level comment ("Data model decision") for
    why a decision-sourced shape's ``example_pairs`` holds decision ids
    rather than comparator pair keys, and why that is sufficient for the
    drafter's generic lookup. Non-decision shapes (``verdict_type`` not
    prefixed ``"decision:"``) and shapes naming no dimension
    (``missing_dimensions == ()``) are skipped — there is no axis to
    record provenance for.

    Pass the result straight through to
    :func:`athenaeum.dimension_proposals.run_dimension_proposal_drafting`'s
    ``coord_origins_by_pair`` parameter.
    """
    out: dict[str, dict[str, str]] = {}
    for shape in shapes:
        if not shape.key.verdict_type.startswith("decision:"):
            continue
        if not shape.key.missing_dimensions:
            continue
        dimension_name = shape.key.missing_dimensions[0]
        for decision_id in shape.example_pairs:
            out[decision_id] = {dimension_name: decision_id}
    return out


__all__ = [
    "UNDERDETERMINED",
    "ShapeKey",
    "MinedShape",
    "mine_underdetermined_shapes",
    "shape_key_for_entry",
    "triggered_shapes",
    "decision_shape_key",
    "mine_decision_shapes",
    "coord_origins_for_decision_shapes",
]
