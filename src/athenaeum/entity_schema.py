# SPDX-License-Identifier: Apache-2.0
"""Entity-class registry resolver — the read-path schema-discovery service.

Issue athenaeum#964: ``recall``'s new ``type`` filter needs a way for BOTH the tool
schema itself (the ``type`` parameter's description, computed at server
construction) and a new schema-query MCP tool to answer "what kinds of things
exist here, and what is queryable?" without hardcoding a class list anywhere.

This module owns exactly that read: :func:`resolve_entity_classes` scans the
compiled wiki once and returns, per entity class, whether it is DECLARED
(present in the operator-editable ``wiki/_schema/types.md`` registry),
OBSERVED (at least one live page carries that ``type:``), its page count, and
the union of frontmatter field KEYS its pages carry (values are never
reported — see the excluded-field omission below). The declared/observed
split matters because the two can legitimately drift: an operator adds a new
class to the corpus before updating ``types.md``, or vice versa — the issue's
own evidence found ``auto-memory`` (559 pages live) absent from a real
``types.md``. Neither state is an error; the resolver reports both facts
rather than picking one as canonical (AC amendment 3).

Layering: a read-path leaf service (peer to :mod:`athenaeum.identity_resolution`
/ :mod:`athenaeum.provenance`). Imports :mod:`athenaeum.models` (frontmatter
primitives, ``load_schema_list``, the ``resolve_page_type`` precedence
resolver — the SAME one :mod:`athenaeum.search` uses for the FTS5/vector
``type`` columns, so a page is found/classified identically by both), and
:mod:`athenaeum.pii` (:data:`~athenaeum.pii.CONTACT_FRONTMATTER_FIELDS`, for
the excluded-field omission rule below — never any PII *value*, only the
field-name allowlist). Never imports :mod:`athenaeum.mcp_server` — the MCP
tool wiring is the CALLER's job.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.models import (
    parse_frontmatter,
    resolve_page_type,
)
from athenaeum.page_relations import is_hidden_split_child
from athenaeum.pii import CONTACT_FRONTMATTER_FIELDS
from athenaeum.schemas import KNOWN_TYPES

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: The set of frontmatter field NAMES this module will never report in an
#: :class:`EntityClassInfo.fields` tuple, even though the corpus may carry
#: them inline (issue athenaeum#427's "belt-and-suspenders" case — the same fields
#: :func:`athenaeum.contact_patterns.is_pii_flagged`/the contact-surface architecture treat
#: as off-corpus). Keys only are ever considered elsewhere in this module;
#: this additionally drops the specific keys that would identify an
#: excluded-surface field's NAME, so the schema-query tool can never become a
#: "which PII fields exist" oracle even by naming (not valuing) them.
_EXCLUDED_SURFACE_FIELD_NAMES: frozenset[str] = frozenset(CONTACT_FRONTMATTER_FIELDS)

#: The fields the ``type`` filter (issue athenaeum#964) implements today. The ONE
#: new MCP tool this issue adds must report this set literally, per the
#: issue's own AC ("must not advertise any field the type filter does not
#: implement") — a single source so the schema-query tool and any future
#: query-capability addition update this list, not a scattered literal.
QUERYABLE_FIELDS: tuple[str, ...] = ("type",)


@dataclass(frozen=True)
class EntityClassInfo:
    """One entity class's declared/observed status, count, and field keys."""

    name: str
    count: int
    declared: bool
    observed: bool
    fields: tuple[str, ...]


class EntityTypesNotUtf8(UnicodeDecodeError):
    """``_schema/types.md`` cannot be read as UTF-8; the message names the file."""

    def __str__(self) -> str:
        return "wiki/_schema/types.md is not UTF-8 text; save it as UTF-8"


def declared_entity_classes(
    store: StorageFacade, *, location: str | None = None
) -> frozenset[str]:
    """Return the declared entity classes from the store's wiki ``_schema/types.md``.

    Public because it is the CHEAP half of :func:`resolve_entity_classes`
    (issue athenaeum#1194): it reads exactly one small file, where the full
    resolver scans every page in the corpus. The MCP server builds its tool
    schemas from this, so ``create_server`` stays O(1) in corpus size.

    Falls back to :data:`athenaeum.schemas.KNOWN_TYPES` — the SAME collapsed
    fallback :mod:`athenaeum.librarian` now uses (issue athenaeum#964 AC 9's "one
    shared fallback", replacing the two independently-drifted copies) — when
    the file is absent OR present-but-empty, both of which
    :func:`~athenaeum.storage.load_schema_list` reports as ``[]``. This is the
    "does not hard-fail" degrade path: a deployment with no (or an empty)
    ``types.md`` still gets a non-empty declared set rather than an error.
    """
    from athenaeum.storage import content_reader_for, load_schema_list

    root = store.directory("wiki", location=location)
    schema_dir = root / "_schema"
    try:
        declared = load_schema_list(content_reader_for(root.parent), schema_dir, "types.md")
    except UnicodeDecodeError as exc:
        raise EntityTypesNotUtf8(
            exc.encoding, exc.object, exc.start, exc.end, exc.reason
        ) from exc
    return frozenset(declared) if declared else frozenset(KNOWN_TYPES)


def resolve_entity_classes(
    store: StorageFacade,
    *,
    include_split: bool = False,
    location: str | None = None,
) -> tuple[EntityClassInfo, ...]:
    """Return every entity class this deployment declares and/or observes.

    A single flat scan of the store's wiki (same shallow, underscore-excluding
    convention as :class:`athenaeum.models.EntityIndex`) computes, per class:
    the live page count, whether it is declared in ``types.md``, whether at
    least one page observes it, and the union of frontmatter field KEYS its
    pages carry (excluded-surface field names omitted — see
    :data:`_EXCLUDED_SURFACE_FIELD_NAMES`; values are never read for this
    purpose at all).

    ``include_split`` (issue athenaeum#2538 AC7): a page whose relation is
    ``via: split`` (:func:`athenaeum.page_relations.is_hidden_split_child`)
    is excluded from both the count and the field-key union by default --
    the same default :func:`athenaeum.enumeration.enumerate_entities`
    applies, so this class's reported ``count`` and ``entity_schema``'s
    page counts agree with what a default-settings ``enumerate_entities``
    call actually returns. Pages attached via ``attach``/``fold``/
    ``manual`` are always counted. Pass ``True`` to count split sub-pages
    too.

    Result is sorted by class name for a deterministic, diff-friendly return
    shape (this backs both the ``recall`` tool schema and the schema-query
    tool — both want a stable order).
    """
    root = store.directory("wiki", location=location)
    declared = declared_entity_classes(store, location=location)
    counts: dict[str, int] = {}
    fields: dict[str, set[str]] = {}

    view = storage.wiki_view(root)
    # Top-level pages only (the shallow scan, athenaeum#1194); ``list`` is
    # recursive, so nested pages are filtered out by name. The scan names classes
    # and fields and returns no page, so it is one decision, not one a page.
    once: dict[Any, Any] = {}
    for item in view.pages.list():
        name = item.key.name
        if "/" in name:
            continue
        with storage.scan_checks(once):
            try:
                data = view.pages.read(name)
                if data is None:
                    continue
                # ``Path.read_text`` semantics: UTF-8, universal newlines.
                text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            except (OSError, UnicodeDecodeError):
                continue
        meta, _ = parse_frontmatter(text)
        if not meta:
            continue
        if not include_split and is_hidden_split_child(meta):
            continue
        cls = resolve_page_type(meta)
        if not cls:
            continue
        counts[cls] = counts.get(cls, 0) + 1
        keys = {
            str(k) for k in meta.keys() if str(k) not in _EXCLUDED_SURFACE_FIELD_NAMES
        }
        fields.setdefault(cls, set()).update(keys)

    names = sorted(declared | set(counts))
    return tuple(
        EntityClassInfo(
            name=name,
            count=counts.get(name, 0),
            declared=name in declared,
            observed=name in counts,
            fields=tuple(sorted(fields.get(name, set()))),
        )
        for name in names
    )


# ---------------------------------------------------------------------------
# Per-process memo (issue athenaeum#1194)
# ---------------------------------------------------------------------------

#: Keyed by ``(resolved wiki_root, include_split)``. The ``include_split`` half
#: (issue athenaeum#2538) is load-bearing: the two flag values are different,
#: cacheable RESULTS, not a performance-only variant of the same answer.
_RESOLVED_CACHE: dict[
    tuple[str, bool], tuple[EntityClassInfo, ...]
] = {}


def resolve_entity_classes_cached(
    store: StorageFacade,
    *,
    include_split: bool = False,
    location: str | None = None,
) -> tuple[EntityClassInfo, ...]:
    """Memoized :func:`resolve_entity_classes`, for long-lived processes.

    Issue athenaeum#1194. The corpus scan is O(pages) — ~4s on the real 23.1k-page
    corpus even with libyaml. A one-shot CLI pays it at most once anyway, but
    the MCP server is a long-lived process whose ``entity_schema`` tool and
    ``recall(type=...)`` unrecognized-value note both want the same answer,
    repeatedly. This wrapper computes it on FIRST use and reuses it for the
    life of the process.

    Deliberately a separate entry point rather than a cache installed inside
    :func:`resolve_entity_classes`: that function stays pure, so every caller
    that resolves a wiki it has just mutated (the CLI, and every test) keeps
    its current read-your-writes semantics. Only callers that opt in — a
    server process whose corpus is not changing under it — get the memo.

    Staleness is the same contract ``create_server`` already documented for
    the pre-athenaeum#1194 compute-once-at-construction behavior: a ``types.md``
    or corpus edit takes effect on the NEXT server start.

    The memo is of the wiki's pages, so a caller who may not read them is neither
    answered from it nor remembered in it.
    """
    if store.read_refusal(location) is not None:
        return resolve_entity_classes(store, include_split=include_split, location=location)
    root = store.directory("wiki", location=location)
    key = (
        os.path.normpath(root) if root.is_absolute() else str(root),
        include_split,
    )
    cached = _RESOLVED_CACHE.get(key)
    if cached is None:
        with storage.noting_unlogged_refusals() as refused:
            cached = resolve_entity_classes(
                store, include_split=include_split, location=location
            )
        if not refused:  # pages were skipped: answer this call only (athenaeum#4229)
            _RESOLVED_CACHE[key] = cached
    return cached


def clear_entity_class_cache() -> None:
    """Drop every :func:`resolve_entity_classes_cached` entry (athenaeum#1194).

    For tests, and for any caller that knows the corpus changed underneath it.
    """
    _RESOLVED_CACHE.clear()
