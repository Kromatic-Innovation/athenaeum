# SPDX-License-Identifier: Apache-2.0
"""Search backend abstraction for athenaeum — the recall/query L3 service.

**Contract:** given a query string (or an already-embedded vector), return
ranked ``(filename, page_name, score)`` hits over the wiki + configured
intake roots; given a corpus, (re)build whichever on-disk index a backend
needs to answer that query cheaply.

**Factoring rule:** this module owns QUERY and RANKING — tokenizing/
embedding a query, scoring or kNN-ranking candidates, and the incremental
index-build bookkeeping (manifests, stat pre-filter, schema versioning) that
makes ranking cheap to keep current. It does NOT own storage: it never
decides where a page lives, what its frontmatter means, or how it is
authorized — those are read from :mod:`athenaeum.models` /
:mod:`athenaeum.authority` and merely filtered on here. Fan-in is high (the
recall hook, the clusterer, the delta compiler, and the cross-scope sweep
all call into this module) — resist adding capability-specific branches;
callers adapt to the three backends' shared ``SearchBackend`` Protocol.

**Layering:** L3 service. Imports only L1 (:mod:`athenaeum.models`,
:mod:`athenaeum.storage.filestore` — issue athenaeum#977, the whole-store adapter seam,
and ``KeywordBackend``'s S6 capability gate, issue athenaeum#981) and L2
(:mod:`athenaeum.authority`, :mod:`athenaeum.pii`) at module scope; never
imports L4 (the domain/pipeline modules — :mod:`athenaeum.tiers`,
:mod:`athenaeum.librarian`, etc.). ``chromadb`` (the ``vector`` backend's
engine) is an optional ``[vector]`` extra: every chromadb import in this
module is function-local so importing ``athenaeum.search`` itself never
requires chromadb to be installed — only calling into ``VectorBackend``
does.

Three backends, one ``SearchBackend`` Protocol: the default ``fts5`` backend
uses SQLite FTS5 with BM25 ranking and porter stemming; ``vector`` uses
chromadb with ``all-MiniLM-L6-v2``; ``keyword`` is a zero-setup scan-on-query
fallback. When the vector backend is configured, the example recall hook
performs a hybrid FTS5+vector merge so that short proper-noun queries still
resolve cleanly — see ``docs/design/recall-architecture.md`` for why each backend is
load-bearing.

**Invariant:** every query path enforces the SAME three exclusions before a
page can occupy a result slot — inactive/expired
(:func:`_is_recall_inactive` — issue athenaeum#904: the recall-time
sibling of :func:`athenaeum.models.is_inactive_memory` that lets an
expired ``bucket: daily`` page stay recall-visible for currency ranking
instead of being hard-filtered; see that function's docstring),
and PII-flagged (:func:`athenaeum.contact_patterns.is_pii_flagged`) — pushed INSIDE the
backend query (not post-filtered) so an excluded page can never occupy a top-k
slot or push a permitted page past the limit. A new backend MUST replicate
both or silently regress athenaeum#191/#427.

Shell hook scripts can call the module-level convenience functions
(``build_fts5_index``, ``query_fts5_index``, ``build_vector_index``,
``query_vector_index``) without constructing backend objects. To bring an
install's indexes up to date, call ``refresh_search_indexes``: the vector
backend reads two.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import heapq
import importlib.util
import json
import logging
import math
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Collection, Container, Iterable, Iterator, Mapping, Sequence
from datetime import date
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, NamedTuple, Protocol, runtime_checkable

from athenaeum import storage
from athenaeum.authority import is_pointer_stub
from athenaeum.config import resolve_index_globs
from athenaeum.config_core import ConfigFileError, UnusableConfig
from athenaeum.contact_patterns import (
    is_pii_flagged,
)
from athenaeum.embedding import disable_onnxruntime_telemetry
from athenaeum.hook_status import (
    MANIFEST_BUILT_AT,
    clear_vector_failures,
    record_degradation,
    record_unrecorded_build,
    unresolved_vector_failures,
    vector_built_at,
)
from athenaeum.models import (
    audience_index_string,
    frontmatter_start,
    is_surface_page,
    parse_access,
    parse_deprecated,
    parse_frontmatter,
    refuse_folder_as_store,
    resolve_page_type,
    underscore_segment_excluded,
    valid_until_expired,
    validity_bound_str,
)
from athenaeum.privacy_rules import awake_rules
from athenaeum.recall_overflow import name_key
from athenaeum.recall_settings import RECALL_HYBRID_K_DEFAULT
from athenaeum.request_context import current_caller
from athenaeum.shown_text import searched_marks, searched_text
from athenaeum.storage import (
    ANY,
    BackendKeyError,
    IndexedRoot,
    ScanStore,
    Store,
    StoreKey,
    as_indexed_surface,
    dir_view,
    is_recallable,
    local,
    open_store,
    page_embedding_disabled,
    page_is_embedded,
    route_for,
    scan_checks,
    storage_policy_configured,
)

# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------

# Issue athenaeum#373: default age (days) for the periodic full-re-hash backstop that
# heals the athenaeum#370 stat pre-filter's blind spot (a content edit preserving both
# mtime and size). Referenced by every ``build_index`` signature, so it is
# defined here before the Protocol; the full rationale lives beside the manifest
# helpers below. Resolved from config by
# ``config.resolve_reindex_full_rehash_max_age_days``.
_DEFAULT_FULL_REHASH_MAX_AGE_DAYS = 7.0


@runtime_checkable
class SearchBackend(Protocol):
    """Interface that all search backends must satisfy."""

    def build_index(
        self,
        store: storage.StorageFacade,
        cache_dir: Path,
        *,
        location: str | None = None,
        indexed_roots: Iterable[IndexedRoot] | None = None,
        incremental: bool = True,
        include_globs: Iterable[str] | None = None,
        exclude_globs: Iterable[str] | None = None,
        as_of: date | None = None,
        full_rehash_max_age_days: float = _DEFAULT_FULL_REHASH_MAX_AGE_DAYS,
        config: dict[str, Any] | None = None,
        only_files: Sequence[Path] | None = None,
    ) -> int:
        """Build or rebuild the search index.

        Args:
            store: The store whose wiki is the primary one (shallow ``*.md`` scan,
                underscore-prefixed files excluded). Entries indexed with a
                bare filename (e.g. ``lean-startup.md``).
            cache_dir: Where the index is persisted.
            location: The store location the wiki is in; ``None`` (the default) is
                the store's own wiki, a surface's name is that surface's root
                (athenaeum#3919).
            indexed_roots: Additional intake roots (recursive scan). Each
                root's entries are indexed with a path of the form
                ``<root_name>/<relpath>`` so recall results disambiguate
                wiki entries from raw intake entries. Intended for the
                ``raw/auto-memory/`` intake tree, but accepts any
                directory. Files named ``MEMORY.md`` (per-scope index
                files) and non-``.md`` files are skipped.
            incremental: When ``True`` (default) and a prior manifest
                exists, diff each page's whole-file content hash against
                the stored manifest and apply only the delta — add new
                pages, re-index changed pages, delete removed pages
                (issue athenaeum#348). A no-op rebuild then touches nothing and
                returns in sub-second time regardless of corpus size.
                When ``False`` (seeding, ``reindex --full``), wipe and
                rebuild from scratch. No prior manifest also forces a full
                build. Setting ``as_of`` (below) also forces a full build.
            include_globs / exclude_globs: Optional corpus-scoping globs
                matched against the indexed name (issue athenaeum#348 COULD). The
                default (``None`` / ``None``) indexes everything — the
                Apollo contact wikis are legitimate name-recall targets and
                must stay indexed by default. This is a footprint/relevance
                knob, not the CPU fix.
            as_of: Issue athenaeum#308 slice 3 — the date the index reflects. The
                inactive filter drops pages outside their
                ``[valid_from, valid_until]`` window relative to THIS date.
                ``None`` (default) means today, so the live index is
                unchanged. Pass a past date to build an as-of *rewind*
                index: a page whose ``valid_until`` had not yet passed on
                that date is included even if it has expired since. An as-of
                build is always a FULL build (a historical snapshot has no
                stable manifest to diff against), written into whatever
                ``cache_dir`` the caller chose (a scratch dir, so the live
                index is untouched).
            full_rehash_max_age_days: Issue athenaeum#373 — the self-healing backstop for
                the athenaeum#370 stat pre-filter. On an INCREMENTAL build, when the
                manifest has not recorded a full re-hash within this many days,
                the stat fast-path is skipped for ONE build: every file is
                re-read and re-hashed so a content edit that preserved both
                ``mtime`` and ``size`` is finally caught. The change delta is
                STILL applied incrementally (no full re-embed / FTS5 rebuild).
                ``0`` / negative = always re-hash; a very large value =
                effectively never. Ignored on a full or as-of build (both
                already re-hash everything).
            config: Issue athenaeum#532 — the resolved ``athenaeum.yaml`` config, used to
                honor the storage-adapter corpus policy: a page whose entity
                class (wiki ``type:``) routes to a surface with ``embedded:
                false`` is dropped from the index at scan time, the same way
                a ``pii:``-flagged page (athenaeum#427) is. ``None`` (default) preserves
                the pre-athenaeum#532 behavior — every page is indexed — and is what the
                shell-hook convenience builders pass. A no-op for the default
                configuration (every class maps to the all-true wiki surface).

        Returns the total number of pages in the index across all roots.
        """
        ...

    def incremental_reuse_blocker(
        self, cache_dir: Path, stored: dict[str, Any] | None
    ) -> str | None:
        """Say why the on-disk index cannot be reused as-is (issue athenaeum#1459).

        Returns a short human-readable reason, or ``None`` when the index at
        ``cache_dir`` may be updated incrementally against the loaded manifest
        ``stored`` (``None`` = no manifest, itself a blocker).

        This is the ONE answer to "is this index usable as-is?". Two callers
        depend on it and MUST NOT reimplement it:

        * :meth:`build_index`, which turns a blocker into a full rebuild;
        * :func:`reindex_would_change`, the athenaeum#1456 SessionEnd
          staleness gate, which turns a blocker into "reindex".

        Those two were written separately until athenaeum#1459 and drifted twice
        in opposite directions (athenaeum#1458 over-reindexed; a deleted index
        under an intact manifest was never rebuilt at all).

        Implementations MUST stay cheap enough to run on every idle SessionEnd:
        manifest fields, ``stat``-class filesystem checks, and at most a
        constant-cost header read. Never open a collection, load an embedding
        model, or walk the corpus. Caller policy (``incremental``, ``as_of``)
        is NOT considered here — only the state of what is on disk.

        Public by name as well as by contract (issue athenaeum#1474). It was
        introduced underscore-prefixed, which is the convention for
        module-private and is the opposite of what this member is for: it is a
        cross-module contract, deliberately called from ``athenaeum.librarian``
        into ``athenaeum.search``, and a reader who trusts the underscore would
        reasonably tidy that call away as a layering violation.
        """
        ...

    def query(
        self,
        query: str,
        cache_dir: Path,
        *,
        n: int = 5,
        exclude: set[str] | None = None,
        wiki_store: storage.StorageFacade | None = None,
        wiki_location: str | None = None,
        as_of: date | None = None,
        type_filter: str | Sequence[str] | None = None,
        metadata_only: bool = False,
        readable: Callable[[str], bool] | None = None,
        as_shown: bool = False,
    ) -> list[tuple[str, str, float]]:
        """Search the index.

        ``readable`` is given for a caller who may read only some of the indexed pages,
        and says which by index file name. The answer (hits, scores, order, and whether
        the index counts as degraded) must be that of an index of those pages alone. An
        engine that hands a query to another one passes it on; one that cannot honor it
        must raise. ``None`` means every page.

        ``metadata_only`` (issue athenaeum#1789 cross-lane regression, tracked
        against athenaeum#1800) restricts the query to a page's identity
        fields (name/tags/aliases/description), excluding body content, for
        callers that need the pre-athenaeum#1789 candidate set. Only
        ``FTS5Backend`` implements this (see its ``query`` docstring for the
        full rationale); every other backend accepts and ignores the
        parameter, matching this Protocol's existing pattern for a param one
        backend needs and the rest don't act on (e.g. ``wiki_store``,
        ``as_of`` below).

        ``wiki_store`` (and ``wiki_location``, the store location its wiki is in,
        ``None`` for the store's own wiki) is used by scan-on-query backends (e.g.
        keyword) that don't maintain an on-disk index; indexed backends ignore it.

        ``as_of`` (issue athenaeum#308 slice 3) pins the temporal view. Indexed
        backends (fts5 / vector) filter at BUILD time, so they IGNORE this
        parameter — an as-of view for them is a matching as-of index (see
        ``build_index``). The scan-on-query ``keyword`` backend honors it
        directly, filtering each page against its validity window at query
        time. ``None`` (default) means today.

        ``type_filter`` (issue athenaeum#964) narrows the search to one or more
        entity classes (a page's ``type:``, resolved via
        :func:`athenaeum.models.resolve_page_type`). Accepts a single class
        name or a sequence of names (OR semantics — a page matching ANY named
        class is eligible); ``None`` (default) or an empty value applies no
        filter, byte-identical to the pre-athenaeum#964 behavior. The value is an
        OPAQUE operator-defined string — it is NEVER validated against
        ``wiki/_schema/types.md`` here (see :mod:`athenaeum.entity_schema` for
        the declared/observed registry a caller can consult before choosing
        one). Every backend MUST push this predicate INSIDE the query (before
        ranking/top-k is selected) — a backend that only post-filters the
        result list returns silently-wrong (too-few or wrongly-ranked)
        answers.

        Returns a list of ``(filename, page_name, score)`` tuples,
        ordered by relevance (best first). The ``filename`` may be a
        bare name (wiki entry) or ``<root_name>/<relpath>`` (extra-root
        entry) — callers resolving to a filesystem path must try each
        configured root in turn.
        """
        ...


# ---------------------------------------------------------------------------
# FTS5 backend
# ---------------------------------------------------------------------------

# Public stopword list — sorted tuple for deterministic CLI output.
# Exposed as the single source of truth so shell hooks and downstream
# callers don't re-hardcode their own copy. See `athenaeum stopwords`
# CLI subcommand. The shipped hook examples reach this list through the
# packaged code rather than re-hardcoding it (athenaeum#1363).
#
# ``current``/``currently`` (issue athenaeum#1789): porter stemming folds
# both to the same stem, so a query using either collides with any page
# whose NAME/tags simply mark it as the live version of a fact (e.g. a
# ``(current)``-suffixed page's ``tags: [..., current]``) — a purely
# structural marker, not a topical match. On a small corpus that marker
# tag is rare enough to carry an outsized BM25 IDF, letting a handful of
# unrelated "current" pages outrank the real answer (measured on the
# ``former_client_not_current`` probe). Filtered the same way the
# existing temporal fillers (``now``, ``old``, ``new``) already are.
STOPWORDS: tuple[str, ...] = tuple(
    sorted(
        set(
            "the and for are but not you all can had her was one our out has his how "
            "its let may new now old see way who did get got him she too use with from "
            "have this that they will been call come each find give help here just know "
            "like long look make many more most much must next only over said same some "
            "such take tell than them then very want well went were what when which "
            "while work also back been being both came does done down even goes going "
            "good keep last left life line made need never part place point right show "
            "small still think those turn used using where would about after again "
            "could every great might often other shall should since start state still "
            "there these thing think three through under until which while world would "
            "years your into just like made over said some than them then time very "
            "want what when will with year does really right going being looking "
            "trying running check please sure okay yeah thanks current currently".split()
        )
    )
)

# Stopwords stripped before building an FTS5 query.
_STOPWORDS: frozenset[str] = frozenset(STOPWORDS)

_DB_NAME = "wiki-index.db"

#: The vector manifest key, and the FTS5 table and column, that record which wiki
#: folder an index was built from (athenaeum#4389).
_SOURCE_KEY = "wiki_root"
_SOURCE_TABLE = "index_source"

# Filenames excluded from the intake scan. ``MEMORY.md`` is the per-scope
# curated index file generated by ``scripts/build-per-scope-memory-index.py``
# — we don't want it appearing as a recall hit because it's a table of
# contents, not a memory. Callers who want to search index files directly
# can do so with a filename-targeted query outside recall.
_INTAKE_SKIP_NAMES: frozenset[str] = frozenset({"MEMORY.md"})


def normalize_type_filter(
    type_filter: str | Sequence[str] | None,
) -> tuple[str, ...] | None:
    """Normalize a ``query(type_filter=...)`` argument to a dedup'd tuple.

    Issue athenaeum#964: accepts a single class name or a sequence, per the
    ``SearchBackend.query`` contract. Returns ``None`` when the input is
    ``None`` or normalizes to nothing (an empty string, an empty sequence, or
    a sequence of only blank strings) — the "no filter" case every backend
    must treat identically to the parameter being absent. Values are
    trimmed but NOT case-folded or otherwise validated: the filter is an
    opaque operator-defined string (see the Protocol docstring).
    """
    if type_filter is None:
        return None
    values = [type_filter] if isinstance(type_filter, str) else list(type_filter)
    normalized = tuple(dict.fromkeys(v.strip() for v in values if v and v.strip()))
    return normalized or None


def _extract_frontmatter_fields(text: str) -> tuple[str, str, str, str]:
    """Parse ``name / tags / aliases / description`` from YAML frontmatter.

    Returns a 4-tuple of strings (empty when not present). Mirrors the
    hand-rolled parser FTS5 used inline — factored out so the intake-root
    scanner shares one implementation.

    Issue athenaeum#1966: a key is only ever recognized as ``name:`` /
    ``tags:`` / ``aliases:`` / ``description:`` when it sits at COLUMN ZERO
    of the frontmatter block (``raw_line`` has no leading space or tab).
    Before this guard, every candidate line was ``.strip()``-ed before the
    ``startswith`` test, so a NESTED key of the same name silently clobbered
    the page's own top-level value. For example::

        field_sources:
          name: user:someone        # nested under a top-level mapping key
        related:
          - kind: x
            name: something         # a second key inside a block-list entry

    Both ``  name: user:someone`` and ``    name: something`` are indented,
    so the column-zero guard below skips them and the page's own top-level
    ``name:`` (if any) is left untouched. The guard applies ONLY to the key
    test itself — it deliberately does NOT gate the two continuation cases
    the scanner already handles on purpose: the folded ``description:``
    continuation (``in_description``, always indented) and a ``tags:``/
    ``aliases:`` block-list ``- item`` line (``in_tags``/``in_aliases``),
    which the real writer emits at column zero (``WikiEntity.render()``) or
    indented depending on dumper settings — both must keep working, and
    neither reaches the key test this guard restricts.

    This is deliberately NOT a YAML parse: ``parse_frontmatter`` returns
    ``{}`` for a block that fails to parse, which would silently de-index a
    page whose frontmatter is malformed but whose ``name:`` is still legible
    to this tolerant scanner. The hand-rolled parser also preserves an
    inline list's original string (``tags: [a, b]`` indexes as ``a, b``),
    which a YAML load would flatten to ``a b``.
    """
    name, tags, aliases, description = "", "", "", ""
    text = text[frontmatter_start(text) :]
    if not text.startswith("---"):
        return name, tags, aliases, description
    end = text.find("---", 4)
    if end <= 0:
        return name, tags, aliases, description
    fm = text[4:end]
    in_description = False
    # Issue athenaeum#1596: ``tags:``/``aliases:`` written by the entity template
    # (and, as of this issue, by a fused auto-memory page's alias list) use
    # YAML BLOCK-list style (``aliases:`` alone, then ``- item`` lines), not
    # the inline ``[a, b]`` style this parser previously assumed. Without
    # this, a block-style aliases list round-trips to the empty string and
    # the page is unreachable by the very names ``aliases:`` exists to
    # preserve. Mirrors ``in_description``'s continuation-line handling.
    in_tags = False
    in_aliases = False
    for raw_line in fm.splitlines():
        # Issue athenaeum#1324: PyYAML folds a plain scalar longer than ~80
        # columns onto indented continuation lines, so a ``description:``
        # written by ``render_frontmatter`` may span several. Join them back
        # (a continuation is any indented line following the key) so the
        # index holds the whole sentence, not its first 80 characters.
        if in_description and raw_line[:1] in (" ", "\t") and raw_line.strip():
            description = f"{description} {raw_line.strip()}"
            continue
        stripped = raw_line.strip()
        if (in_tags or in_aliases) and stripped.startswith("-"):
            item = stripped[1:].strip().strip("\"'")
            if item:
                if in_tags:
                    tags = f"{tags} {item}".strip()
                else:
                    aliases = f"{aliases} {item}".strip()
            continue
        in_description = False
        in_tags = False
        in_aliases = False
        # Issue athenaeum#1966: only a column-zero line can be one of the
        # four recognized keys — see the docstring's worked example. An
        # indented line falls through every branch below untouched (its
        # flags were already reset above), so a nested same-named key is
        # inert rather than overwriting the page's own top-level value.
        is_top_level = raw_line[:1] not in (" ", "\t")
        line = stripped
        if is_top_level and line.startswith("name:"):
            name = line[5:].strip().strip("\"'")
        elif is_top_level and line.startswith("tags:"):
            value = line[5:].strip()
            if value:
                tags = value.strip("[]")
            else:
                in_tags = True
        elif is_top_level and line.startswith("aliases:"):
            value = line[8:].strip()
            if value:
                aliases = value.strip("[]")
            else:
                in_aliases = True
        elif is_top_level and line.startswith("description:"):
            description = line[12:].strip()
            in_description = True
    # Strip the YAML quote delimiters ONCE, over the fully joined value — a
    # quoted scalar's closing quote sits on its LAST folded line, and
    # stripping per line would also eat a legitimate apostrophe ending an
    # interior line.
    description = description.strip("\"'")
    return name, tags, aliases, description


def _wiki_relpath_excluded(rel: Path) -> bool:
    """True when *rel* (a path relative to ``wiki_root``) is excluded from
    recall/indexing by the underscore-prefix convention.

    Issue athenaeum#898: the documented convention below ("underscore-prefixed
    files are excluded") was, in every RECURSIVE ``wiki_root`` walk, actually
    implemented as "underscore-prefixed *filenames* are excluded" — a check
    on ``path.name`` only. That is exactly right for a FLAT scan (there are
    no subdirectories to miss), but ``wiki_root`` also holds operational
    subdirectories now: quarantine (``wiki/_quarantine/<source>/<name>.md``,
    athenaeum#898) moves a raw file OUT of compile after it repeatedly exceeded a
    per-file bound, but the file keeps its ORIGINAL basename — so a
    filename-only check let it sail straight through a recursive walk
    unfiltered, meaning a file quarantined *for being poison* stopped being
    compiled but STARTED being served as a recall hit (inverting the whole
    point of quarantine). This checks every path SEGMENT, not just the leaf
    filename, so any current or future ``_``-prefixed operational
    subdirectory under ``wiki_root`` is covered by the same one rule.
    """
    return underscore_segment_excluded(rel.parts)


def _md_relpaths(view: storage.DirView | None) -> list[Path]:
    """Every ``.md`` file under *view* as a path relative to it, sorted.

    What ``root.rglob("*.md")`` found, ``_``- and ``.``-prefixed directories included
    (callers apply their own exclusions); ``[]`` for a missing directory, and for no
    view (a root the view of which was refused).
    """
    if view is None:
        return []
    try:
        found = view.pages.list(hidden=True)
    except (OSError, local.LocalRefusal):
        return []
    return [Path(meta.key.name) for meta in found]


def _iter_wiki_entries(
    store: storage.StorageFacade | None = None, *, location: str | None = None
) -> Iterable[tuple[str, Path]]:
    """Yield ``(filename, full_path)`` for wiki markdown pages.

    Wiki is a flat shallow scan — underscore-prefixed files are excluded
    (``_index.md``, ``_pending_questions.md``, etc.). Flat, so this never
    needs :func:`_wiki_relpath_excluded`'s directory-segment check — there
    are no subdirectories to walk into in the first place.
    """
    if store is None:  # no store lists no pages, as an unreadable wiki does
        return
    wiki_res = _wiki_at(store, location)
    wiki_dir = wiki_res.store.directory("wiki", location=wiki_res.location)
    try:
        found = dir_view(wiki_dir).files.list(recursive=False, pattern="*.md")
    except (OSError, local.LocalRefusal):
        return
    for meta in found:
        fname = meta.key.name
        if fname.startswith("_"):
            continue
        if fname in _INTAKE_SKIP_NAMES:
            continue
        yield fname, wiki_dir / fname


# ---------------------------------------------------------------------------
# Incremental indexing helpers (issue athenaeum#348)
# ---------------------------------------------------------------------------
#
# Both indexed backends persist a per-page WHOLE-FILE content hash in a JSON
# sidecar manifest next to their index artifact. On rebuild they diff the
# current files against the stored hashes and apply only the delta — add
# new, re-index changed, delete removed. Hashing the whole file (frontmatter
# + body) means a frontmatter-only change (e.g. issue athenaeum#312 audience) is
# caught just as a body edit is; a body-only hash would miss it. Inactive
# memories (issue athenaeum#191) are filtered out BEFORE hashing, so a page that flips
# to inactive drops out of the manifest and is treated as a deletion.

# Manifest sidecar filenames (co-located with each backend's index artifact).
_FTS5_MANIFEST = "fts5-manifest.json"
_VECTOR_MANIFEST = "vector-manifest.json"

# Issue athenaeum#373: ``_DEFAULT_FULL_REHASH_MAX_AGE_DAYS`` (defined above the Protocol)
# bounds the stat pre-filter's blind window — an incremental build that has not
# re-hashed everything within that many days ignores the stat fast-path for ONE
# build (re-reads + re-hashes every file) while still applying the change delta
# incrementally, so a content edit preserving both mtime and size is caught
# without paying for a full re-embed.

# Top-level manifest key recording the epoch-seconds timestamp of the last build
# that re-hashed every file (a full rebuild or a stale-triggered incremental
# re-hash). Absent (a pre-athenaeum#373 manifest) => treated as infinitely stale, so the
# first build after this ships does one full re-hash and stamps it.
_MANIFEST_REHASH_KEY = "last_full_rehash_at"

# Issue athenaeum#977 (S2 of the whole-store adapter design, athenaeum#911): the manifest's
# top-level ``version`` schema stamp for the opaque-version-token ``stats``
# shape (design note §6.2 D3). A manifest whose ``version`` is not this value
# — including every pre-athenaeum#977 manifest (v1 hashes-only, or the old v2
# ``[mtime_ns, size, valid_until]`` shape) — is schema-incompatible: it is
# treated exactly like a v1 manifest (no usable stats), forcing ONE full
# re-hash on the next build (the same mechanism issue athenaeum#373's periodic
# backstop already models), after which the write path stamps this version.
#
# 4: the recorded date is empty for a ``bucket: daily`` page (:func:`_index_until`).
# A version 3 record holds one, which would drop the page once when it passes.
#
# 6: the hash of a page with a pointer to a withheld value, or an id of the engine, in it
# says how the page is indexed (:func:`_index_hash`). The one re-hash this forces finds
# those pages changed, and only them.
_STORE_STATS_SCHEMA_VERSION = 6

#: A page's text as the search engines take it: one fixed marker for each pointer to a
#: withheld value. An engine that held the id in a pointer would find, rank or place a page
#: by it, and one value has one pointer on every page (athenaeum#4510). What a remote
#: caller searches, and what is embedded, has the ids left out too (:func:`searched_text`).
_indexed_text = storage.pointer_view(lambda _rule: False)


def _uncompiled_text(text: str, config: dict[str, Any] | None) -> str:
    """The text of a raw-intake note as a remote caller searches it, and as it is embedded:
    without the values a privacy rule flags too (:func:`~athenaeum.shown_text.uncompiled_view`)."""
    return searched_text(storage.without_values(text, config))


def _index_hash(data: bytes, text: str, *, rules: bytes = b"") -> str:
    """The hash an index records for a page: of its bytes, and of its form when indexed.

    A page without a pointer or an id keeps the plain hash of its bytes, so an index made
    before they were left out stays good for it. *rules* stands for the privacy rules
    in effect, for a raw-intake note: how it is indexed depends on them.
    """
    digest = hashlib.sha256(data)
    if rules:
        digest.update(b"\0uncompiled\0" + rules)
    if searched_text(text) != text:
        digest.update(b"\0indexed as shown")
    return digest.hexdigest()


def _now() -> float:
    """Return the current epoch seconds.

    A module-level indirection (not cached) so tests can monkeypatch the clock
    to age a manifest past the full-re-hash staleness window (issue athenaeum#373).
    """
    return time.time()


# Default embedding model (issue athenaeum#315 slice). Kept as the documented default;
# the one-time seed re-embed that incremental seeding requires is the natural
# opportunity to evaluate a stronger model (see VectorBackend).
DEFAULT_EMBEDDING_MODEL = "all-MiniLM-L6-v2"


def _save_raw_labels(
    config: dict[str, Any] | None,
    indexed_roots: Iterable[IndexedRoot] | None,
    cache_dir: Path,
    only_files: Sequence[Path] | None,
) -> None:
    """Keep the labels of the raw files with the index (athenaeum#4526)."""
    from athenaeum.raw_access import save_raw_labels

    save_raw_labels(config, indexed_roots, cache_dir, only_update=only_files is not None)


def _passes_globs(
    indexed_name: str,
    include_globs: Iterable[str] | None,
    exclude_globs: Iterable[str] | None,
) -> bool:
    """Return True if ``indexed_name`` survives the include/exclude globs.

    Default (both ``None``) indexes everything. ``include_globs`` is an
    allow-list (the name must match at least one); ``exclude_globs`` is a
    deny-list applied after. Globs match the indexed name — the bare
    filename for wiki entries or ``<root_name>/<relpath>`` for extra roots.
    """
    if include_globs:
        include = list(include_globs)
        if include and not any(fnmatch(indexed_name, g) for g in include):
            return False
    if exclude_globs:
        for g in exclude_globs:
            if fnmatch(indexed_name, g):
                return False
    return True


def _is_recall_inactive(meta: dict[str, Any] | None, as_of: date | None = None) -> bool:
    """Recall-time inactive predicate (issue athenaeum#904) — the SAME as
    :func:`athenaeum.models.is_inactive_memory` EXCEPT a ``bucket: daily``
    page's expired ``valid_until`` does NOT make it inactive here.

    **Why this cannot just be** ``is_inactive_memory``: that predicate is the
    single shared gate for BOTH recall visibility (this module's three
    backends) AND C3 merge-compile member-activeness
    (:meth:`athenaeum.models.AutoMemoryFile.is_inactive`) — the athenaeum#308 doc's
    own words are "so they stay in lockstep". AC4's "deprioritizes, does not
    filter" needs an expired ``daily``-bucket PAGE to remain recall-visible;
    but an expired ``daily``-bucket raw MEMBER must still stop contributing
    new content to the compiled page — that is what "a rapidly-overwritten
    daily status collapses to its latest value" (the issue's own framing)
    means. Loosening the SHARED predicate would do both at once and
    silently resurrect stale content into compiled pages, which nothing in
    the athenaeum#904 design brief asks for. So this is a SEPARATE, local predicate,
    used ONLY by this module's recall query/build gates
    (:meth:`KeywordBackend.query`, :func:`_scan_indexed_records`) — never by
    :meth:`athenaeum.models.AutoMemoryFile.is_inactive`, which keeps calling
    ``is_inactive_memory`` completely unchanged. Deliberately built from
    only :mod:`athenaeum.models`' PRE-EXISTING primitives
    (:func:`~athenaeum.models.parse_superseded_by`,
    :func:`~athenaeum.models.parse_deprecated`,
    :func:`~athenaeum.models.valid_until_expired`) plus a raw ``bucket``
    frontmatter read, rather than importing a models-layer helper — the
    "recall gate, not a general validity concept" scoping belongs at this
    layer, not L1.

    A ``bucket: daily`` page that instead flows through here is picked up by
    recall's currency-aware ranking
    (:func:`athenaeum.recall_service._is_deprioritized_for_currency`), which
    ranks it lower rather than hiding it — the deterministic sweep
    (:mod:`athenaeum.decay_sweep`) is what eventually removes it from the
    live tree, on the operator's own cadence, never recall itself.

    Issue athenaeum#1493: a declared ``superseded_by`` pointer is, likewise, NOT a
    recall-inactive reason here even though :func:`~athenaeum.models.is_inactive_memory`
    treats it as one for C3 compile purposes (those two predicates diverging is
    exactly why this is a separate local predicate — see above). A superseded
    page stays indexed/scanned so it remains reachable via explicit recall;
    :func:`athenaeum.recall_service._reorder_hits_by_supersession` demotes it below
    its replacement and the per-hit render marks it, the same demote-don't-
    filter shape ``bucket: daily`` currency already uses one paragraph up. This
    is a genuine behavior change from the pre-athenaeum#1493 shape (which DID hard-
    exclude a ``superseded_by`` page from recall, matching
    :func:`~athenaeum.models.parse_superseded_by`'s docstring at the time) —
    see that function's updated docstring for the C3-only half of the split.

    ``weekly``/``durable``/unbucketed pages are BYTE-IDENTICAL to
    ``is_inactive_memory`` here — the divergence fires for ``bucket: daily``
    AND for a declared ``superseded_by``, which is what keeps "a corpus with
    no buckets and no supersession anywhere is completely unaffected" true
    for this function too.

    The FTS5/vector incremental builds agree: their stat fast-path
    (:func:`_scan_indexed_records`) re-checks an unchanged page from the
    ``valid_until`` in its stat record, and :func:`_index_until` records none for
    a ``daily``-bucket page.
    """
    if not meta:
        return False
    if parse_deprecated(meta):
        return True
    if meta.get("bucket") == "daily":
        return False
    return valid_until_expired(meta, as_of)


def _index_until(meta: dict[str, Any] | None) -> str:
    """The date after which a page leaves the index, or ``""`` when none does that.

    What a build records, so that a later one can drop the page without reading it.
    A ``bucket: daily`` page stays indexed past its ``valid_until``
    (:func:`_is_recall_inactive`): recording its date dropped the page on one
    incremental build and read it back in on the next.
    """
    if meta and meta.get("bucket") == "daily":
        return ""
    return validity_bound_str(meta or {}, "valid_until")


def _kept_index(
    store: storage.StorageFacade,
    location: str | None,
    config: dict[str, Any] | None,
    present: bool,
) -> bool:
    """Whether a build must leave the index as it is, because ``athenaeum.yaml`` cannot be
    used: an index built on the defaults holds what the settings leave out (athenaeum#4552).
    Raises :class:`~athenaeum.config_core.ConfigFileError` when there is no index to keep."""
    try:
        if isinstance(config, UnusableConfig):
            raise ConfigFileError(config.reason)
        storage.require_usable_config_file(storage.compile_wiki(store, location)[2])
    except ConfigFileError as exc:
        if not present:
            raise
        logging.getLogger(__name__).warning("%s; the index is left as it is", exc)
        return True
    return False


#: The manifest entry for the settings that say which pages an index leaves out.
_EXCLUSIONS_KEY = "page_exclusions"


def _exclusions_token(config: dict[str, Any] | None) -> str | None:
    """A hash of those settings, ``None`` for a store with none."""
    found = {k: (config or {}).get(k) for k in ("storage", "privacy") if (config or {}).get(k)}
    if not found:
        return None
    return hashlib.sha256(json.dumps(found, sort_keys=True, default=str).encode()).hexdigest()


def _exclusions_changed(manifest: dict[str, Any] | None, config: dict[str, Any] | None) -> bool:
    """Whether a page an earlier build let in may have to leave: every page is read again
    then, since a page that did not change keeps its row without being looked at."""
    return manifest is not None and manifest.get(_EXCLUSIONS_KEY) != _exclusions_token(config)


def _exclusions_record(
    config: dict[str, Any] | None, manifest: dict[str, Any] | None, *, partial: bool
) -> dict[str, Any]:
    """A build of named files only checked no other page, so it keeps what was recorded."""
    token = (manifest or {}).get(_EXCLUSIONS_KEY) if partial else _exclusions_token(config)
    return {} if token is None else {_EXCLUSIONS_KEY: token}


def _index_exclusion_reason(
    meta: dict[str, Any] | None,
    *,
    as_of: date | None = None,
    config: dict[str, Any] | None = None,
) -> str | None:
    """Why a page stays out of the search index, or ``None`` when it is indexed.

    The single list of index-build exclusions :func:`_scan_indexed_records`
    applies, as a reason rather than a bare boolean, so a reader can tell
    a page dropped ONLY for an expired ``valid_until`` apart from one that is
    deprecated, PII-flagged or embedding-excluded. Issue athenaeum#3321 needs
    that split: ``recall`` keeps applying the athenaeum#308 validity window
    (an expired page is not indexed), but entity enumeration lists an entity
    page whatever its ``valid_until`` — see
    :meth:`FTS5Backend.expired_candidates_by_type`.

    Reasons, checked in this order:

    * ``"deprecated"`` — the page declares itself deprecated (athenaeum#191).
    * ``"pii"`` — a truthy ``pii:`` flag (athenaeum#427).
    * ``"not-embedded"`` — the storage-adapter corpus policy routes the page's
      class to an ``embedded: false`` surface (athenaeum#532), or the page
      itself declares ``embedded: false`` (athenaeum#716). With
      ``config is None`` only the page-level override applies.
    * ``"expired"`` — :func:`_is_recall_inactive` for any reason other than
      deprecation, which is the ``valid_until`` upper bound relative to
      ``as_of`` (athenaeum#308; a ``bucket: daily`` page is never
      ``"expired"`` here, athenaeum#904).

    Every exclusion that is not about time wins over ``"expired"``, so a page
    reported ``"expired"`` would be indexed if its ``valid_until`` were open.
    """
    if not meta:
        return None
    if parse_deprecated(meta):
        return "deprecated"
    if is_pii_flagged(meta):
        return "pii"
    if config is not None:
        page_type = str(meta.get("type") or "")
        if not page_is_embedded(meta, page_type, config):
            return "not-embedded"
    elif page_embedding_disabled(meta):
        return "not-embedded"
    if _is_recall_inactive(meta, as_of):
        return "expired"
    return None


def _wiki_page_kept(
    rel: str, include: list[str] | None, exclude: list[str] | None
) -> bool:
    """Whether a wiki-surface key is a page the index scan considers at all.

    Flat ``.md`` only, no underscore-prefixed or skip-listed names, then the
    include/exclude globs. Shared by :func:`_scan_indexed_records` and
    :meth:`FTS5Backend.expired_candidates_by_type` so both see the same
    file set.
    """
    if "/" in rel or not rel.endswith(".md") or rel.startswith("_"):
        return False
    if rel in _INTAKE_SKIP_NAMES:
        return False
    return _passes_globs(rel, include, exclude)


def _extra_page_kept(
    rel: str,
    root_name: str,
    is_intake: bool,
    include: list[str] | None,
    exclude: list[str] | None,
) -> bool:
    """Whether an extra-root key is a page the index scan considers at all.

    Recursive ``.md`` only, no skip-listed names. A ``_``-prefixed directory
    of a page store (``_store/``) is operational, never a page: the same
    segment rule the wiki scan applies. A raw-intake root keeps its own
    layout (auto-memory's ``_unscoped/`` holds real notes), so it is exempt.
    Globs match ``<root_name>/<rel>``.
    """
    if not (rel.endswith(".md") if is_intake else is_surface_page(rel)):
        return False
    if Path(rel).name in _INTAKE_SKIP_NAMES:
        return False
    return _passes_globs(f"{root_name}/{rel}", include, exclude)


def _scan_surface(
    store: ScanStore,
    surface: str,
    *,
    keep: Callable[[str], bool],
    prior_versions: Mapping[str, str] | None = None,
    names: Sequence[str] | None = None,
) -> tuple[dict[str, Any], Mapping[StoreKey, bytes]]:
    """List *surface* once and batch-read only the changed/added subset.

    Issue athenaeum#977 (S2), design note §3.5 P1/P3: :meth:`Store.iter_meta`
    replaces the former per-page ``path.stat()`` with ONE listing call
    regardless of corpus size ``N``, and :meth:`Store.read_many` replaces the
    former per-page ``path.read_bytes()`` with ONE batched read of exactly
    the ``c`` keys whose version differs from *prior_versions* (or has none)
    — never ``N`` individual reads. *keep* is applied INSIDE the listing
    loop, before a key can enter the read set, so a filtered-out object
    (wrong extension, an operational subdirectory, a skip-listed name) is
    never fetched — matching the pre-athenaeum#977 walk, which filtered before
    ever calling ``stat``/``read`` on a page.

    Returns ``(current, contents)``: *current* is ``{relative_key:
    athenaeum.storage.filestore.ObjectMeta}`` for every KEPT object; *contents* is
    ``read_many``'s result for the changed/added subset (``{}`` — no ``read_many`` call at
    all — when
    nothing changed, the common no-op-rebuild case).

    With *names*, nothing is listed: only those objects of *surface* are looked at.
    """
    current: dict[str, Any] = {}
    to_read: list[StoreKey] = []
    versions = prior_versions or {}
    listed = (
        store.iter_meta(surface)
        if names is None
        else filter(None, (store.meta_of(StoreKey(surface, name)) for name in names))
    )
    for meta in listed:
        rel = meta.key.key
        if not keep(rel):
            continue
        current[rel] = meta
        if versions.get(rel) != meta.version:
            to_read.append(meta.key)
    contents = store.read_many(to_read) if to_read else {}
    return current, contents


def _scan_indexed_records(
    wiki_store: storage.StorageFacade,
    indexed_roots: Iterable[IndexedRoot] | None,
    *,
    wiki_location: str | None = None,
    include_globs: Iterable[str] | None = None,
    exclude_globs: Iterable[str] | None = None,
    as_of: date | None = None,
    prior: dict[str, tuple[str, str, str]] | None = None,
    config: dict[str, Any] | None = None,
    only_files: Sequence[Path] | None = None,
    policy: _IntakePolicy | None = None,
) -> Iterator[tuple[str, Path, str, str, dict[str, Any], tuple[str, str]]]:
    """Yield ``(indexed_name, path, hash, text, meta, statrec)`` per active page.

    With *only_files* and a *prior*, no folder is listed: every other page of *prior* is
    yielded as it was recorded, and only those files are read. That is for a writer
    that knows what it wrote; a change anyone else made waits for the next listing.

    Issue athenaeum#977 (S2 of the whole-store adapter design, athenaeum#911): this scan
    is built on the ``Store`` bulk primitives (design note §6.2) via
    :func:`_scan_surface` instead of a per-page ``path.stat()`` +
    ``path.read_bytes()`` walk. One :class:`~athenaeum.storage.filestore.FilesystemStore`
    is constructed per call, scoped to *wiki_store* (surface ``"wiki"``, flat —
    a listed key nested under an operational subdirectory such as
    ``_quarantine`` is excluded exactly like the old non-recursive
    ``os.listdir`` walk) plus one synthetic surface per *indexed_roots* entry
    (recursive, ``.md``-only, name-prefixed — unchanged from the pre-existing
    convention). No caller-visible signature change: this remains an internal
    helper over filesystem ``Path``s, matching S1's "no callers migrated"
    scoping — the store is an implementation detail of THIS scan, not exposed
    outward. (``_iter_wiki_entries`` above is left untouched: it also serves
    ``athenaeum.recurring_claims``, which wants a plain ``Path`` enumeration
    rather than the store abstraction, so the "which files count" rule is
    necessarily re-expressed here rather than shared.)

    ``content_hash`` is the sha256 of the whole file (frontmatter + body).
    ``text`` is the full decoded file (callers truncate as needed for the
    index document). ``statrec`` is ``(version, valid_until_iso)`` — *version*
    is the store adapter's opaque token (design note §6.2 D3; ``mtime_ns:size``
    for ``FilesystemStore`` — compared for equality only, never parsed).
    Inactive memories are filtered here so they are absent from both index
    and manifest — the incremental differ then treats an active→inactive
    flip as a deletion. Unreadable/vanished files are skipped.

    Issue athenaeum#427: a page carrying a truthy ``pii:`` frontmatter flag (see
    :func:`athenaeum.contact_patterns.is_pii_flagged`) is ALSO filtered out here, same as
    an inactive memory — belt-and-suspenders exclusion for PII inline in
    narrative on a page an operator has not (or not yet, athenaeum#437) moved to the
    excluded storage surface. It never enters the index or the manifest, so a
    page later un-flagged picks back up on the next incremental build exactly
    like a re-activated memory would.

    ``as_of`` (issue athenaeum#308 slice 3) pins the temporal view: a page outside its
    validity window relative to ``as_of`` (default today) is filtered out here,
    exactly like a athenaeum#191 tombstone. Only an as-of BUILD passes this (and an as-of
    build is always full), so the manifest a normal live rebuild diffs against is
    never contaminated by a historical view.

    ``prior`` (issue athenaeum#370, opaque-token schema per athenaeum#977) enables the
    stat pre-filter: a map ``indexed_name -> (version, valid_until_iso, hash)``
    from the last manifest. When a file's CURRENT store version matches its
    prior entry, its body is NOT read or re-hashed — the stored hash is
    reused (rsync-style heuristic). The page was active last build (only
    active pages are in the manifest) and its content is unchanged, so it
    stays active EXCEPT if its ``valid_until`` has since expired relative to
    ``as_of`` — that time-varying bound is re-checked from the stored date
    without a read, preserving the athenaeum#308 date-expiry semantics.
    Version-matched rows yield placeholder ``text=""``/``meta={}``: callers
    only consume those for the add/change delta, whose members always fail
    the version match and are freshly read (via one batched ``read_many``
    call per surface — design note P3 — never one read per file). ``prior``
    MUST be ``None``/empty for a full (re)build — a full build inserts every
    scanned record, so the placeholders would corrupt it. Callers pass
    ``prior`` only on the incremental-apply path.

    *policy* is the relevance policy the raw-intake notes are filtered by
    (athenaeum#4492), read here when ``None``. A build reads it first, so that the
    policy it records with the index is the one it applied.
    """
    wiki_res = _wiki_at(wiki_store, wiki_location)
    wiki_dir = wiki_res.store.directory("wiki", location=wiki_res.location)
    include = list(include_globs) if include_globs else None
    exclude = list(exclude_globs) if exclude_globs else None
    prior_map = prior or {}

    roots: dict[str, Path] = {"wiki": wiki_dir}
    indexed_surfaces: list[tuple[str, str, bool]] = []  # (surface, name prefix, is_intake)
    for i, item in enumerate(indexed_roots or ()):
        spec = as_indexed_surface(item)
        if not local.probe(spec.root).is_dir:
            continue
        surface = f"extra{i}"
        roots[surface] = spec.root
        indexed_surfaces.append((surface, spec.prefix, bool(getattr(spec, "intake", False))))
    store = ScanStore(wiki_dir, roots)
    intake = {surface for surface, _name, is_intake in indexed_surfaces if is_intake}
    rules = repr(awake_rules(config)).encode("utf-8") if intake else b""

    # Issue athenaeum#2648: a raw-intake note whose declared type/tags resolve to
    # a relevance-policy ``never`` (and that lacks the explicit-remember marker)
    # never enters the index, so recall and the hook cannot surface it before
    # compile drops it. The policy is read only when there is an intake root to
    # filter; a missing file is a no-op. A file that cannot be read keeps every
    # raw-intake note out (athenaeum#4492): which notes it marks is unknown.
    if policy is None and any(is_intake for _s, _n, is_intake in indexed_surfaces):
        policy = _load_intake_relevance_policy(wiki_res.store, location=wiki_res.location)
    if policy is not None and policy.problem is not None:
        intake_prefixes = {name for _s, name, is_intake in indexed_surfaces if is_intake}
        indexed_surfaces = [found for found in indexed_surfaces if not found[2]]
        prior_map = _without_prefixes(prior_map, intake_prefixes)

    def _path_in_surface(key: StoreKey) -> Path:
        return roots[key.surface] / key.key

    def _decode(
        indexed_name: str,
        key: StoreKey,
        meta_obj: Any,
        contents: Mapping[StoreKey, bytes],
    ) -> tuple[str, Path, str, str, dict[str, Any], tuple[str, str]] | None:
        prior_rec = prior_map.get(indexed_name)
        if prior_rec is not None and prior_rec[0] == meta_obj.version:
            # Version fast-path: content unchanged since the last active build.
            # Re-check ONLY the time-varying upper bound (superseded_by /
            # deprecated are content-based and cannot change without a version
            # change). ``valid_until`` may have crossed ``as_of`` (default
            # today) with no content edit — drop the page then so it becomes a
            # manifest ``removed`` and leaves the index (issue athenaeum#308).
            stored_vu = prior_rec[1]
            if stored_vu and valid_until_expired({"valid_until": stored_vu}, as_of):
                return None
            return (
                indexed_name,
                _path_in_surface(key),
                prior_rec[2],
                "",
                {},
                (meta_obj.version, stored_vu),
            )
        data = contents.get(key)
        if data is None:  # pragma: no cover - defensive: vanished between list and read
            return None
        text = data.decode("utf-8", errors="replace")
        content_hash = _index_hash(data, text, rules=rules if key.surface in intake else b"")
        meta, _ = parse_frontmatter(text)
        # Every reason a page stays out of the index and the manifest lives in
        # ONE helper, so enumeration (issue athenaeum#3321) can tell which pages
        # were dropped only for their ``valid_until`` — see
        # :func:`_index_exclusion_reason`.
        if _index_exclusion_reason(meta, as_of=as_of, config=config) is not None:
            return None
        vu = _index_until(meta)
        return indexed_name, _path_in_surface(key), content_hash, text, meta, (meta_obj.version, vu)

    one_by_one = only_files is not None and bool(prior_map)

    def _named(surface: str) -> list[str] | None:
        """The *only_files* inside *surface*, by their names there; ``None`` to list it."""
        if not one_by_one:
            return None
        root = local.probe(roots[surface]).resolved
        found = []
        for path in only_files or ():
            at = local.probe(path).resolved
            if root in at.parents:
                found.append(at.relative_to(root).as_posix())
        return found

    if one_by_one:
        # A named file is judged below, by what it holds now: yielding its recorded
        # entry too would give one page two rows, or keep a page that has to leave.
        named = set(_named("wiki") or ())
        for surface, root_name, _is_intake in indexed_surfaces:
            named.update(f"{root_name}/{name}" for name in _named(surface) or ())
        for name, (version, until, content_hash) in prior_map.items():
            if name in named:
                continue
            if not (until and valid_until_expired({"valid_until": until}, as_of)):
                yield name, wiki_dir / name, content_hash, "", {}, (version, until)

    # -- wiki: flat surface, .md only, no underscore/skip-listed names ------
    def _wiki_keep(rel: str) -> bool:
        return _wiki_page_kept(rel, include, exclude)

    wiki_prior_versions = {
        name: rec[0] for name, rec in prior_map.items() if "/" not in name
    }
    wiki_current, wiki_contents = _scan_surface(
        store,
        "wiki",
        keep=_wiki_keep,
        prior_versions=wiki_prior_versions,
        names=_named("wiki"),
    )
    for rel in sorted(wiki_current):
        record = _decode(rel, wiki_current[rel].key, wiki_current[rel], wiki_contents)
        if record is not None:
            yield record

    # -- extra roots: recursive, .md only, name-prefixed --------------------
    relevance_policy = policy.rules if policy is not None else None
    for surface, root_name, is_intake in indexed_surfaces:
        name_prefix = root_name + "/"

        def _extra_keep(
            rel: str, _root_name: str = root_name, _is_intake: bool = is_intake
        ) -> bool:
            return _extra_page_kept(rel, _root_name, _is_intake, include, exclude)

        surface_prior_versions = {
            name[len(name_prefix) :]: rec[0]
            for name, rec in prior_map.items()
            if name.startswith(name_prefix)
        }
        extra_current, extra_contents = _scan_surface(
            store,
            surface,
            keep=_extra_keep,
            prior_versions=surface_prior_versions,
            names=_named(surface),
        )
        for rel in sorted(extra_current):
            indexed_name = f"{root_name}/{rel}"
            record = _decode(
                indexed_name, extra_current[rel].key, extra_current[rel], extra_contents
            )
            if record is None:
                continue
            if is_intake and relevance_policy is not None and record[3]:
                # ``record[3]`` is empty only for a version-matched placeholder
                # row, which an earlier build admitted under this same policy
                # (:func:`_prior_under_policy`).
                from athenaeum.relevance_policy import gate_raw_content

                gate = gate_raw_content(relevance_policy, record[3])
                if gate.drops:
                    # Any covered item keeps the WHOLE raw out: a hit renders
                    # the raw file itself, so indexing only its uncovered
                    # items would still surface the covered ones. Compile
                    # drops the covered items and the rest is recallable
                    # from the compiled page.
                    continue
            yield record


class _IntakePolicy(NamedTuple):
    """The relevance policy as one index build applies it to raw-intake notes."""

    #: The policy, or ``None`` when no rule filters anything.
    rules: Any
    #: What the index records: the rules' hash, or one of the two words below.
    token: str
    #: Why the file cannot be read, ``None`` when it can or there is none.
    problem: str | None = None


#: The manifest key holding :attr:`_IntakePolicy.token` (athenaeum#4492).
_POLICY_KEY = "relevance_policy"
_POLICY_ABSENT = "absent"
_POLICY_UNREADABLE = "unreadable"
_POLICY_MIXED = "mixed"


def _require_caller() -> None:
    """Refuse an index build of raw notes when nobody says who runs it (athenaeum#4492).

    Without a caller the policy file cannot be read, and callers are explicit: a
    build does not choose one for itself.
    """
    if current_caller() is None:
        raise storage.NoCallerError(
            "no caller is set, so relevance-policy.md cannot be read and the search "
            "index was not built; run the build inside "
            '`with acting_as(RequestContext.system("cli")):` '
            "(both names are in athenaeum.request_context)"
        )


def _require_caller_for_intake(indexed_roots: Iterable[IndexedRoot] | None) -> None:
    """:func:`_require_caller`, when *indexed_roots* holds a raw-intake folder.

    Asked before a build changes anything.
    """
    for item in indexed_roots or ():
        spec = as_indexed_surface(item)
        if getattr(spec, "intake", False) and local.probe(spec.root).is_dir:
            _require_caller()
            return


def _intake_prefixes(indexed_roots: Iterable[IndexedRoot] | None) -> set[str]:
    """The indexed-name prefixes of the raw-intake folders in *indexed_roots*."""
    specs = map(as_indexed_surface, indexed_roots or ())
    return {spec.prefix for spec in specs if getattr(spec, "intake", False)}


def _under_prefixes(name: str, prefixes: set[str]) -> bool:
    head, sep, _rest = name.partition("/")
    return bool(sep) and head in prefixes


def _without_prefixes(
    prior: dict[str, tuple[str, str, str]], prefixes: set[str]
) -> dict[str, tuple[str, str, str]]:
    return {n: rec for n, rec in prior.items() if not _under_prefixes(n, prefixes)}


def _load_intake_relevance_policy(
    store: storage.StorageFacade, *, location: str | None = None, warn: bool = True
) -> _IntakePolicy:
    """Read the relevance policy for an index build, as the ambient caller.

    Raises with no caller set, and when that caller is refused the file: a refusal
    says nothing about the file, so it must not strip the notes from an index every
    caller shares.
    """
    from athenaeum.relevance_policy_file import load_relevance_policy

    _require_caller()
    res = _wiki_at(store, location)
    try:
        policy = load_relevance_policy(
            res.store, location=res.location, occupied_is_error=True
        )
    except storage.AccessDenied:
        raise  # an OSError too, but it says nothing about the file
    except (ValueError, OSError, local.LocalRefusal, storage.BackendError) as exc:
        if warn:
            import logging

            logging.getLogger(__name__).warning(
                "relevance-policy.md cannot be read; raw intake notes are left out of "
                "the search index until it is fixed (%s)",
                exc,
            )
        return _IntakePolicy(None, _POLICY_UNREADABLE, str(exc))
    if not policy.rules:
        return _IntakePolicy(None, _POLICY_ABSENT)
    return _IntakePolicy(policy, policy.canonical_hash())


def _policy_for_build(
    store: storage.StorageFacade,
    location: str | None,
    indexed_roots: Iterable[IndexedRoot] | None,
) -> _IntakePolicy | None:
    """The policy for a build over *indexed_roots*, ``None`` with no intake folder."""
    for item in indexed_roots or ():
        spec = as_indexed_surface(item)
        if getattr(spec, "intake", False) and local.probe(spec.root).is_dir:
            return _load_intake_relevance_policy(store, location=location)
    return None


def _policy_changed(manifest: dict[str, Any] | None, policy: _IntakePolicy | None) -> bool:
    """Whether *manifest*'s index was built under another policy than *policy*.

    A manifest that records none is from a build that may have applied none. That
    matters only when there is a policy now.
    """
    if manifest is None or policy is None:
        return False
    recorded = manifest.get(_POLICY_KEY)
    if recorded is None:
        return policy.token != _POLICY_ABSENT
    return bool(recorded != policy.token)


def _prior_under_policy(
    prior: dict[str, tuple[str, str, str]] | None,
    manifest: dict[str, Any] | None,
    policy: _IntakePolicy | None,
    indexed_roots: Iterable[IndexedRoot] | None,
) -> dict[str, tuple[str, str, str]] | None:
    """*prior* without the raw notes admitted under another policy.

    Their files are then read again and checked (athenaeum#4492). Notes an earlier
    policy kept out are in no manifest, so they are read on every build already.
    """
    if not prior or policy is None or policy.rules is None:
        return prior
    if not _policy_changed(manifest, policy):
        return prior
    return _without_prefixes(prior, _intake_prefixes(indexed_roots))


def _policy_record(
    policy: _IntakePolicy | None, manifest: dict[str, Any] | None, *, partial: bool
) -> dict[str, Any]:
    """The manifest entry for a finished build.

    A *partial* build, of named files only, checked no other note: it keeps what
    *manifest* recorded, so that the next build over all the files still checks them.
    Under another policy than that one it records that the notes were checked under
    more than one, so that going back to the recorded one checks them too.
    """
    found = policy.token if policy is not None else None
    if partial:
        recorded = (manifest or {}).get(_POLICY_KEY)
        if recorded is None or found is None or found == recorded:
            found = recorded
        else:
            found = _POLICY_MIXED
    return {} if found is None else {_POLICY_KEY: found}


def relevance_policy_problem(
    store: storage.StorageFacade, *, wiki_location: str | None = None
) -> str | None:
    """Why index builds leave raw intake notes out, or ``None`` when they do not."""
    wiki_at = storage.compile_wiki(store, wiki_location)[0]
    found = _load_intake_relevance_policy(
        wiki_at.store, location=wiki_at.location, warn=False
    )
    return found.problem


def _compute_delta(
    current_hashes: dict[str, str],
    stored_hashes: dict[str, str],
) -> tuple[list[str], list[str], list[str]]:
    """Return ``(added, changed, removed)`` indexed-name lists.

    ``added``: present now, absent from the manifest.
    ``changed``: present in both, whole-file hash differs.
    ``removed``: in the manifest, absent now (deleted or gone inactive).
    """
    added = [k for k in current_hashes if k not in stored_hashes]
    changed = [
        k
        for k, h in current_hashes.items()
        if k in stored_hashes and stored_hashes[k] != h
    ]
    removed = [k for k in stored_hashes if k not in current_hashes]
    return added, changed, removed


#: The state kind of each manifest sidecar (``_FTS5_MANIFEST`` / ``_VECTOR_MANIFEST``).
_MANIFEST_KINDS = {
    _FTS5_MANIFEST: "fts5_manifest",
    _VECTOR_MANIFEST: "vector_manifest",
}

#: Planning attempts a manifest read-modify-write makes before it gives up on a
#: manifest that keeps changing under it.
_MANIFEST_ATTEMPTS = 8


def _manifest_state(path: Path) -> local.State:
    """The state kind behind the manifest sidecar at *path* (named ``<cache_dir>/<name>``)."""
    return local.state(_MANIFEST_KINDS[Path(path).name], cache_dir=Path(path).parent)


def _load_manifest(path: Path) -> dict[str, Any] | None:
    """Load a manifest sidecar, or ``None`` when absent/unreadable/malformed."""
    try:
        found = _manifest_state(path).get()
    except (OSError, ValueError, local.LocalRefusal):
        return None
    if found is None or not isinstance(found.value, dict):
        return None
    return found.value


def _manifest_hashes(manifest: dict[str, Any] | None) -> dict[str, str]:
    """Extract the ``{indexed_name: hash}`` map from a loaded manifest."""
    if not manifest:
        return {}
    hashes = manifest.get("hashes")
    if isinstance(hashes, dict):
        return {str(k): str(v) for k, v in hashes.items()}
    return {}


def _manifest_stats(manifest: dict[str, Any] | None) -> dict[str, tuple[str, str]]:
    """Extract the ``{indexed_name: (version, valid_until)}`` stat map.

    Issue athenaeum#370's stat pre-filter, re-keyed on the opaque store-adapter
    version token by issue athenaeum#977 (design note §6.2 D3: ``version`` is
    compared for equality only, never parsed — for ``FilesystemStore`` today
    it happens to be ``mtime_ns:size``, but callers must not assume that
    shape). ``manifest["version"]`` is this schema's stamp
    (``_STORE_STATS_SCHEMA_VERSION``): a manifest that does not carry it —
    every pre-athenaeum#977 manifest, whether v1 (hashes-only) or the old v2
    ``[mtime_ns, size, valid_until]`` shape — is schema-incompatible and
    returns ``{}`` here exactly like a v1 manifest always has, which forces a
    one-time full re-hash of every file (the same forced-rehash backstop
    issue athenaeum#373 already models) and the manifest upgrades to the current
    schema on the next write. Each stored entry is a ``[version,
    valid_until]`` list (JSON has no tuples); rows that do not parse are
    skipped individually (fail to a re-hash for that one file), never
    crashing the build.
    """
    if not manifest or manifest.get("version") != _STORE_STATS_SCHEMA_VERSION:
        return {}
    stats = manifest.get("stats")
    if not isinstance(stats, dict):
        return {}
    out: dict[str, tuple[str, str]] = {}
    for name, rec in stats.items():
        try:
            version, vu = rec[0], rec[1]
            out[str(name)] = (str(version), str(vu or ""))
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _manifest_last_full_rehash(manifest: dict[str, Any] | None) -> float | None:
    """Read the manifest's ``last_full_rehash_at`` epoch seconds (issue athenaeum#373).

    ``None`` when absent (a pre-athenaeum#373 manifest) or malformed — the caller treats
    that as infinitely stale and forces one full re-hash. A ``bool`` (a subclass
    of ``int``) is rejected so a stray ``true`` cannot read as ``1.0``.
    """
    if not manifest:
        return None
    raw = manifest.get(_MANIFEST_REHASH_KEY)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _full_rehash_due(
    manifest: dict[str, Any] | None,
    full_rehash_max_age_days: float,
    *,
    now: float | None = None,
) -> bool:
    """Is the issue athenaeum#373 periodic full re-hash due for ``manifest``?

    The ONE implementation of the backstop condition, so the three places that
    ask it cannot drift apart (issue athenaeum#1472):

    * :meth:`FTS5Backend.build_index` and :meth:`VectorBackend.build_index`,
      which turn it into ``prior=None`` for one build — every file re-read and
      re-hashed, the change delta still applied incrementally;
    * :func:`reindex_would_change`, the issue athenaeum#1456 SessionEnd
      staleness gate, which turns it into "reindex" so an otherwise-idle tick
      actually gives the build that chance. Before athenaeum#1472 the preview
      inherited athenaeum#370's stat pre-filter without this correction, so a
      content edit that preserved BOTH ``mtime`` and ``size`` was never
      detected on the idle path at all — permanently, not merely until the
      next tick.

    Deliberately NOT an ``incremental_reuse_blocker`` reason: a backstop-due
    index IS reusable as-is, and folding the condition in there would make both
    builds take the ``not do_incremental`` branch — an FTS5 table wipe and, on
    the vector backend, an ``rmtree`` plus a full re-embed of the corpus every
    ``full_rehash_max_age_days``. athenaeum#373's whole design point is that the
    re-hash is full while the delta stays incremental, and this preserves it.

    True when the manifest has never recorded a full re-hash (a pre-athenaeum#373
    manifest, or a malformed value), when it predates the opaque-token stats
    schema (issue athenaeum#977 — the forced re-hash also re-stamps the version
    rather than silently preserving a timestamp from before the schema
    changed), or when more than ``full_rehash_max_age_days`` have elapsed since
    the last one. ``now`` defaults to :func:`_now`; callers that already read
    the clock pass their own so one build reasons about a single instant.
    """
    last_rehash = _manifest_last_full_rehash(manifest)
    if last_rehash is None:
        return True
    if manifest is not None and manifest.get("version") != _STORE_STATS_SCHEMA_VERSION:
        return True
    if now is None:
        now = _now()
    return (now - last_rehash) > (full_rehash_max_age_days * 86400.0)


def _named_prior(manifest: dict[str, Any] | None) -> dict[str, tuple[str, str, str]]:
    """*manifest*'s pages for a build of named files, which takes the others as recorded.

    A page with a hash and no stat (its build failed) keeps both facts: it is not taken
    for a removed one, and the next build that lists the pages still redoes it.
    """
    stats = _manifest_stats(manifest)
    return {
        name: (*stats.get(name, ("", "")), found)
        for name, found in _manifest_hashes(manifest).items()
    }


def _scan_prior(
    manifest: dict[str, Any] | None,
    beside: dict[str, Any] | None = None,
) -> dict[str, tuple[str, str, str]]:
    """Join a manifest's hashes + stats into the scan's ``prior`` map (athenaeum#370).

    Returns ``{indexed_name: (version, valid_until, hash)}`` for names that
    have BOTH a hash and a stat entry — unchanged from athenaeum#370's join, just
    keyed on the opaque store-adapter version token (athenaeum#977) instead of a raw
    ``(mtime_ns, size)`` pair. A name missing either (e.g. every name in a
    schema-incompatible manifest, which ``_manifest_stats`` reports as having
    no ``stats``) is omitted, so it is read and re-hashed exactly once — after
    which the write records its stat in the current schema.

    *beside* is the manifest of the other index over the same pages. A name on which
    the two disagree is omitted too: one build has read the page since, and seen a
    change its stat does not show (a class policy, an edit that kept time and size), so
    both read it now instead of differing until the next full re-hash (athenaeum#4418).
    """
    hashes = _manifest_hashes(manifest)
    stats = _manifest_stats(manifest)
    out: dict[str, tuple[str, str, str]] = {}
    for name, (version, vu) in stats.items():
        h = hashes.get(name)
        if h is not None:
            out[name] = (version, vu, h)
    if beside is not None:
        for name in _delta_names(hashes, _manifest_hashes(beside)):
            out.pop(name, None)
    return out


def _write_manifest(
    path: Path,
    hashes: dict[str, str],
    extra: dict[str, Any] | None = None,
    stats: dict[str, tuple[str, str]] | None = None,
    last_full_rehash_at: float | None = None,
) -> None:
    """Atomically write the manifest sidecar.

    ``stats`` (issue athenaeum#370, opaque-token schema per athenaeum#977) persists the
    per-file ``(version, valid_until)`` alongside the hash so the next
    build's stat pre-filter can skip re-reading unchanged files. Bumped to
    ``version: _STORE_STATS_SCHEMA_VERSION`` when stats are written; a reader
    that only knows ``hashes`` is unaffected (still present).

    ``last_full_rehash_at`` (issue athenaeum#373) records the epoch seconds of the most
    recent build that re-hashed every file (a full rebuild, a stale-triggered
    incremental re-hash, or a schema-stamp mismatch — athenaeum#977). The
    stale-detection backstop reads it to decide when to force the next full
    re-hash; a fresh incremental build PRESERVES the prior value by passing it
    back unchanged. ``None`` omits the key.
    """
    version = _STORE_STATS_SCHEMA_VERSION if stats is not None else 1
    payload: dict[str, Any] = {"version": version, "hashes": hashes}
    if stats is not None:
        payload["stats"] = {k: [v[0], v[1]] for k, v in stats.items()}
    if last_full_rehash_at is not None:
        payload[_MANIFEST_REHASH_KEY] = last_full_rehash_at
    if extra:
        payload.update(extra)
    # A build rewrites the whole manifest from its own scan, so this overwrites
    # (``ANY``) as the temp-file-and-rename it replaces did: there is no prior
    # manifest value to merge, and a build that lost a race is simply redone.
    _manifest_state(path).put(payload, expect=ANY, sort_keys=False)


#: Surface label of the flat wiki root (``wiki`` is a reserved index prefix, see
#: :func:`athenaeum.storage.validate_indexed_surfaces`).
WIKI_SURFACE = "wiki"


def surface_of(indexed_name: str) -> str:
    """The surface an indexed name belongs to (athenaeum#2990, design note §9).

    The wiki root is flat, so a name with no ``/`` is on :data:`WIKI_SURFACE`;
    every other surface's names are ``<prefix>/<relpath>`` and its prefix
    (unique, ``/``-free, enforced at config time) is its surface label. Derived
    rather than carried, so the scan's record shape is unchanged.
    """
    head, sep, _rest = indexed_name.partition("/")
    return head if sep else WIKI_SURFACE


def _prune_manifest_surface(manifest_path: Path, surface: str) -> None:
    """:func:`_prune_manifest` for the entries of one surface."""
    _prune_manifest(manifest_path, lambda name: surface_of(name) == surface)


def _prune_manifest(manifest_path: Path, gone: Callable[[str], bool]) -> None:
    """Drop the entries *gone* names from a manifest sidecar, keeping the rest verbatim.

    Without this, a removed surface that is still mounted would be skipped by
    the next incremental build (hash unchanged -> not "added") and stay absent
    from the index. Other surfaces' entries are copied, never recomputed.
    """
    state = _manifest_state(manifest_path)
    for _ in range(_MANIFEST_ATTEMPTS):
        try:
            found = state.get()
        except (OSError, ValueError):
            return
        if found is None or not isinstance(found.value, dict):
            return
        # Plan from what was just read; a manifest that changed since makes the
        # store below fail on its version and the next pass plans again.
        manifest = dict(found.value)
        for key in ("hashes", "stats"):
            section = manifest.get(key)
            if isinstance(section, dict):
                manifest[key] = {
                    k: v for k, v in section.items() if not gone(str(k))
                }
        try:
            state.put(manifest, expect=found.version, sort_keys=False)
        except local.VersionConflict:
            continue
        return
    raise local.VersionConflict(
        f"manifest {manifest_path} kept changing; gave up pruning it "
        f"after {_MANIFEST_ATTEMPTS} attempts"
    )


def _index_present(cache_dir: Path) -> bool:
    """Whether the FTS5 index file exists under *cache_dir*."""
    return local.probe(Path(cache_dir) / _DB_NAME).is_file


def _wiki_source(wiki_res: storage.Resolved) -> str:
    """The wiki folder an index built from *wiki_res* records (athenaeum#4389).

    Only the folder's name is kept, to tell two stores' indexes apart; pages are still
    read through the store. A location alone names a role, the same for every store."""
    folder = wiki_res.store.directory("wiki", location=wiki_res.location)
    return str(local.probe(folder).resolved)


def index_source(conn: sqlite3.Connection) -> str | None:
    """The wiki folder recorded in an FTS5 index, ``None`` when it records none."""
    if not conn.execute(f"PRAGMA table_info({_SOURCE_TABLE})").fetchall():
        return None
    row = conn.execute(f"SELECT {_SOURCE_KEY} FROM {_SOURCE_TABLE}").fetchone()
    return None if row is None else str(row[0])


def _fts5_source(cache_dir: Path) -> str | None:
    try:
        conn = _index_conn(cache_dir)
        try:
            return index_source(conn)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return None


def vector_source(cache_dir: Path) -> str | None:
    """The wiki folder the vector manifest records, ``None`` when it records none."""
    manifest = _load_manifest(Path(cache_dir) / _VECTOR_MANIFEST)
    found = manifest.get(_SOURCE_KEY) if manifest else None
    return str(found) if found else None


def _index_conn(cache_dir: Path, *, read_only: bool = True) -> sqlite3.Connection:
    """A connection to the FTS5 index under *cache_dir*.

    Read-only unless asked: a reader never creates the file or its directory.
    """
    return local.sqlite("wiki_index", cache_dir=Path(cache_dir), read_only=read_only)


#: Seconds a build waits for another one, by who asks. A build takes seconds, so the
#: first is only reached when one hangs; a tool call must answer.
_FTS5_LOCK_WAIT_SEC = 30.0
FTS5_TOOL_LOCK_WAIT_SEC = 5.0
#: A session is waiting for the hook that builds, and the other build is refreshing the
#: same index.
FTS5_HOOK_LOCK_WAIT_SEC = 1.0


class IndexBusy(RuntimeError):
    """Another process is building an index this build needs; nothing was changed in it."""


#: A build that may only update embeds this many pages at most: about a minute of work
#: at the end of a command.
ONLY_UPDATE_PAGES = 200


class FullRebuildNeeded(RuntimeError):
    """A vector build that may only update found more work than that.

    Nothing was changed. A build of that size belongs to ``athenaeum run`` and
    ``athenaeum reindex``.
    """


@contextlib.contextmanager
def _fts5_build_lock(cache_dir: Path, wait: float) -> Iterator[None]:
    """Be the one writer of the FTS5 index and its manifest, or raise :class:`IndexBusy`.

    An ``flock`` on a file of its own: the kernel drops it with its holder, and closing
    the index file elsewhere in the process does not, as it does SQLite's own locks.
    Taken last and held for one build: the run lock is always taken before it, and no
    other lock is waited for under it but the manifest's own. Not re-entrant.

    The commit of a writer that was killed is undone here only: the holder's first
    connection that can write does it.
    """
    deadline = time.monotonic() + wait
    while True:
        with local.try_lock("fts5_build_lock", cache_dir=Path(cache_dir)) as held:
            if held:
                yield
                return
        if time.monotonic() >= deadline:
            raise IndexBusy(
                # No path: a tool returns this text to a remote caller too.
                "another process is building the FTS5 index; nothing was changed, try again"
            )
        time.sleep(0.05)


def undo_killed_commit(cache_dir: Path) -> None:
    """Make the FTS5 index readable again after a build was killed during its commit.

    SQLite then refuses every read until a writer has put the old rows back, so searches
    find nothing. They match the manifest, which a build writes last, so the index is as
    good as before that build (athenaeum#4447). Does nothing while another process
    builds: the journal is then of a commit that is still running.
    """
    if not local.probe(Path(cache_dir) / f"{_DB_NAME}-journal").exists:
        return
    with contextlib.suppress(IndexBusy, sqlite3.Error, OSError, local.LocalRefusal):
        with _fts5_build_lock(cache_dir, 0.0):
            conn = _index_conn(cache_dir, read_only=False)
            try:
                conn.execute("PRAGMA user_version").fetchone()
            finally:
                conn.close()


#: The constants of SQLite's ``bm25()``, which it does not let a caller set.
_BM25_K1, _BM25_B = 1.2, 0.75


def _fts5_row_tokens(size: bytes) -> int:
    """The words in one row, from its ``wiki_docsize`` record: one varint a column."""
    total = value = 0
    for byte in size:
        value = (value << 7) | (byte & 0x7F)
        if byte < 0x80:
            total += value
            value = 0
    return total


def _schema_of(conn: sqlite3.Connection, table: str) -> str:
    """``temp`` when *table* was made for this connection, else ``main``."""
    found = conn.execute("SELECT 1 FROM temp.sqlite_master WHERE name = ?", (table,)).fetchone()
    return "main" if found is None else "temp"


def _fts5_phrase_hits(
    conn: sqlite3.Connection,
    phrases: Sequence[str],
    weights: Mapping[str, float],
    rows: Container[int],
    table: str = "wiki",
) -> Iterator[dict[int, float]]:
    """For each of *phrases*, the *rows* that hold it, with its count in each.

    An occurrence counts as the weight of its column; a column that is not in *weights*
    is not looked at. The words are split and stemmed by the tokenizer of the index.
    """
    conn.execute(
        f"CREATE VIRTUAL TABLE temp.asked USING fts5(phrase, {FTS5Backend._TOKENIZE_SQL})"
    )
    conn.executemany("INSERT INTO temp.asked(rowid, phrase) VALUES (?, ?)", enumerate(phrases))
    conn.execute("CREATE VIRTUAL TABLE temp.asked_words USING fts5vocab(temp, asked, instance)")
    conn.execute(
        f"CREATE VIRTUAL TABLE temp.wiki_words USING "
        f"fts5vocab({_schema_of(conn, table)}, {table}, instance)"
    )
    words: list[list[str]] = [[] for _ in phrases]
    for place, word in conn.execute("SELECT doc, term FROM temp.asked_words ORDER BY doc, offset"):
        words[place].append(word)
    order = {column: at for at, column in enumerate(weights)}
    columns = list(weights)
    where = "SELECT doc, col, offset FROM temp.wiki_words WHERE term = ?"
    for phrase in words:
        found: dict[int, float] = {}
        if len(phrase) == 1:
            for row, column, _ in conn.execute(where, phrase):
                if column in order and row in rows:
                    found[row] = found.get(row, 0.0) + weights[column]
        elif phrase:
            starts: set[tuple[int, int, int]] | None = None
            for at, word in enumerate(phrase):
                here = {
                    (row, order[column], offset - at)
                    for row, column, offset in conn.execute(where, (word,))
                    if column in order and row in rows
                }
                starts = here if starts is None else starts & here
            for row, column_at, _ in sorted(starts or ()):
                found[row] = found.get(row, 0.0) + weights[columns[column_at]]
        yield found


class FTS5Backend:
    """SQLite FTS5 full-text search with BM25 ranking and porter stemming."""

    # Issue athenaeum#530 (M7): on-disk schema version, stamped into the SQLite DB via
    # ``PRAGMA user_version`` at build time and checked before every incremental
    # build. Bump this whenever the ``wiki`` table shape changes (column set,
    # order, or tokenizer). A DB whose stamp does not match — including a legacy
    # DB that predates the stamp (``user_version`` defaults to 0) — is force-
    # rebuilt instead of reused, so a stale-shaped table can never survive an
    # incremental build and turn every audience-filtered query into a silent
    # ``OperationalError`` → empty recall. Version 2 == the ``audience``-aware
    # shape (athenaeum#312); version 3 == the ``type``-aware shape (issue athenaeum#964,
    # AC amendment 1); version 4 == the ``memory_tier``-aware shape (issue
    # athenaeum#1120); version 5 == that column REMOVED again (issue
    # athenaeum#1514, which retired the hot/warm retrieval-cost vocabulary
    # the column carried — see ``docs/modules/retention.md``). The removal
    # needs a bump for the same reason the addition did: an unchanged page's
    # stat-matched incremental scan never re-reads its frontmatter, so
    # without it an existing v4 DB would keep an eight-column ``wiki`` table
    # while this build path inserts seven values, and every incremental
    # build would raise straight into an empty recall. The stamp mismatch
    # force-rebuilds instead, which is safe here because the index is a
    # derived cache — no corpus content is lost by rebuilding it. Version 6
    # (issue athenaeum#1789) adds the ``body`` column: before this, FTS5 only
    # ever indexed frontmatter (name/tags/aliases/description) — a fact
    # stated only in a page's prose body was invisible to FTS5 MATCH no
    # matter how the query or ranking was tuned, which is the root cause of
    # the ``confidentiality_rule``/``budget_threshold_current`` coverage
    # misses (see ``tests/evals/test_recall_covers_grep.py``'s
    # ``_FTS5_XFAIL``): the grep baseline reads the rendered body, FTS5's
    # index never did. Column-set change, so this needs the same bump every
    # prior shape change did.
    #
    # Version 7 (athenaeum#2990) adds the ``surface`` column so one surface's
    # rows can be listed and removed without touching another's.
    #
    # Version 8 adds the table ``wiki_shown``: each row of ``wiki`` as a remote caller is
    # shown it (:mod:`athenaeum.shown_text`). A search for such a caller looks at no other.
    _SCHEMA_VERSION = 8
    _VERSION_WITHOUT_SHOWN = 7
    _SHOWN = "wiki_shown"

    #: Cap on how much of a page's body is indexed (characters), mirroring
    #: ``VectorBackend._DOC_LIMIT``'s precedent for bounding a per-page
    #: index footprint. Generous relative to the hand-authored eval corpus's
    #: page bodies (a few hundred chars) so no probe fixture is truncated;
    #: bounds the cost of a pathologically large real page without needing
    #: a second knob.
    _BODY_LIMIT = 4000

    # BM25 column weights (issue athenaeum#1789): ``name``/``aliases`` carry
    # a page's identity and are weighted well above ``body`` so a page that
    # matches by title/alias (the disambiguation win the
    # ``person_not_repo``/``repo_not_person`` probes pin) is not diluted by
    # adding the (much longer) body column to the row — FTS5's bm25 length-
    # normalizes over the WHOLE row, so a naive equal-weight body column
    # would systematically depress every other column's contribution.
    # Order matches the indexed (non-UNINDEXED) columns in ``_CREATE_SQL``:
    # filename, name, tags, aliases, description, body.
    # Values measured empirically against ``tests/evals/test_recall_covers_grep.py``'s
    # xfail set (issue athenaeum#1789): high enough on name/aliases to keep the
    # ``person_not_repo``/``repo_not_person`` disambiguation win (the eponymous
    # repo page's body names its namesake person, so an unweighted body column
    # pulls it inside the top 5), low enough on body that a coverage-only match
    # (a fact that exists ONLY in body — see the schema-bump comment above)
    # still surfaces without every ballast/distractor page that merely shares a
    # body word crowding out the real answer.
    #
    # Body weight lowered from 0.4 to 0.15 (issue athenaeum#1789 rebase
    # regression, PR athenaeum#1807): rebasing onto athenaeum#1792's
    # disambiguation-guard tests exposed that 0.4 let ``person-rowan-
    # wrenfield`` (a body-only match — its own page prose describes the
    # repo, so "rowanwrenfield"/"repository" appear in its body) re-enter
    # the ``repo_not_person`` probe's top 5 at ``core`` scale, purely on
    # that body mention (name/tags/aliases/description all score zero for
    # it — see the bm25 per-column breakdown in the PR body). A direct
    # sweep of the body weight through pytest (0.4 down to 0.0, both
    # scales, against the disambiguation guard AND the two body-only
    # coverage probes ``confidentiality_rule``/``budget_threshold_current``)
    # found 0.1-0.3 clears the disambiguation guard at both scales while
    # keeping both coverage probes passing; 0.05 and below starts losing
    # ``confidentiality_rule`` (its only distinguishing terms —
    # ``engagement``/``details``/``another`` — live in body). 0.15 sits
    # comfortably clear of both edges (0.05 and 0.4) — this is the value the
    # full-probe re-verification below was actually run against, not a
    # midpoint chosen for its own sake. Re-verified with a full non-
    # aggregation probe sweep at 0.15: no ``_FTS5_XFAIL`` entry changes
    # status except the two intended coverage gains (removed below).
    _BM25_WEIGHTS: tuple[float, ...] = (1.0, 8.0, 4.0, 8.0, 3.0, 0.15)

    #: The indexed columns, in the order of :attr:`_BM25_WEIGHTS`; ``body`` is last.
    _RANKED_COLUMNS = ("filename", "name", "tags", "aliases", "description", "body")

    # SQL fragments shared by the full and incremental build paths. ``type``
    # is UNINDEXED (out of the BM25 term space, exact-matched via WHERE) —
    # same storage shape ``audience`` established (issue athenaeum#312).
    _TOKENIZE_SQL = 'tokenize="porter unicode61"'
    _CREATE_SQL = (
        "CREATE VIRTUAL TABLE IF NOT EXISTS wiki USING fts5"
        "(filename, name, tags, aliases, description, body, audience UNINDEXED, "
        f"type UNINDEXED, surface UNINDEXED, {_TOKENIZE_SQL})"
    )
    _INSERT_SQL = "INSERT INTO wiki VALUES (?,?,?,?,?,?,?,?,?)"
    #: The same columns; a row has the ``rowid`` it has in ``wiki``.
    _CREATE_SHOWN_SQL = _CREATE_SQL.replace("EXISTS wiki USING", "EXISTS wiki_shown USING")
    _INSERT_SHOWN_SQL = (
        "INSERT INTO wiki_shown(rowid, filename, name, tags, aliases, description, body, "
        "audience, type, surface) VALUES (?,?,?,?,?,?,?,?,?,?)"
    )

    def _insert(
        self,
        conn: sqlite3.Connection,
        records: Iterable[tuple[str, Path, str, str, dict[str, Any], tuple[str, str]]],
        config: dict[str, Any] | None,
        intake: set[str],
    ) -> int:
        """Insert each of the scanned *records*; return how many there were. *intake* has the
        name prefixes of the raw-intake folders. A note there whose file name or uid cannot be told
        (:func:`~athenaeum.storage.tellable_name`) has no row in :attr:`_SHOWN`."""
        count = 0
        tellable = storage.tellable_name(config)
        for name, path, _h, text, meta, _s in records:
            row = self._row_for(name, path, text, meta, config=config)
            rowid = conn.execute(self._INSERT_SQL, row).lastrowid
            shown = row
            uncompiled = _under_prefixes(name, intake)
            count += 1
            if uncompiled and not (tellable(name) and tellable(str(meta.get("uid") or ""))):
                continue
            if uncompiled or searched_text(text) != text:
                view: Callable[[str], str] = searched_text
                if uncompiled:
                    view = functools.partial(_uncompiled_text, config=config)
                shown = self._row_for(name, path, text, meta, config=config, view=view)
            conn.execute(self._INSERT_SHOWN_SQL, (rowid, *shown))
        return count

    def incremental_reuse_blocker(
        self, cache_dir: Path, stored: dict[str, Any] | None
    ) -> str | None:
        """Why this on-disk index cannot be reused as-is, or ``None`` (athenaeum#1459).

        The single answer to "is this index usable as-is?", shared by
        :meth:`build_index` (which turns a blocker into a full rebuild) and by
        :func:`reindex_would_change` (which turns a blocker into "the
        index is stale, reindex"). Before athenaeum#1459 the two were written
        separately and had already drifted twice in opposite directions —
        athenaeum#1458 was the over-reindex half, this is the under-reindex
        half — so they share one implementation now rather than two lists of
        checks that must be kept in sync by hand.

        Deliberately CHEAP: a ``stat`` and one ``PRAGMA user_version`` read.
        The preview calls this on every idle SessionEnd, so it must never open
        a collection or load an embedding model. ``incremental`` and ``as_of``
        are NOT considered here — they are caller policy, not index state, and
        the preview has neither.
        """
        if stored is None:
            return "no manifest"
        db_path = cache_dir / _DB_NAME
        if not _index_present(cache_dir):
            return f"index db missing at {db_path}"
        found = self._db_schema_version(db_path)
        if found != self._SCHEMA_VERSION:
            return f"db schema version {found}, expected {self._SCHEMA_VERSION}"
        return None

    @staticmethod
    def _db_schema_version(db_path: Path) -> int:
        """Read the DB's ``PRAGMA user_version`` (issue athenaeum#530 M7).

        Returns 0 for a missing/unreadable DB or one that was never stamped —
        both of which must NOT be reused for an incremental build.
        """
        try:
            conn = _index_conn(Path(db_path).parent)
        except (sqlite3.Error, OSError):
            return 0
        try:
            row = conn.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row else 0
        except sqlite3.Error:
            return 0
        finally:
            conn.close()

    def _stamp_schema_version(self, conn: sqlite3.Connection) -> None:
        """Stamp the current schema version into the DB (issue athenaeum#530 M7).

        ``PRAGMA user_version`` does not accept bound parameters, so the value
        is interpolated — safe because it is our own integer class constant.
        """
        conn.execute(f"PRAGMA user_version = {int(self._SCHEMA_VERSION)}")

    @staticmethod
    def _row_for(
        indexed_name: str,
        path: Path,
        text: str,
        meta: dict[str, Any],
        *,
        config: dict[str, Any] | None = None,
        view: Callable[[str], str] = str,
    ) -> tuple[str, str, str, str, str, str, str, str, str]:
        """Build the FTS5 row tuple for one page, each text as *view* gives it."""
        text = _indexed_text(text)  # before a field is read or cut
        name, tags, aliases, description = _extract_frontmatter_fields(text)
        if not name:
            # For extra-root entries use the leaf stem (not the prefixed
            # indexed_name) so recall results show a clean title.
            name = path.stem
        # Issue athenaeum#1789: the body — everything after the frontmatter
        # close fence — is what a grep baseline over the rendered page
        # actually reads (``tests/evals/test_recall_covers_grep.py``'s
        # ``_grep_hits``), and prior to this it was never part of the FTS5
        # index at all (only name/tags/aliases/description were). Reuses the
        # SAME ``parse_frontmatter`` split ``KeywordBackend.query`` already
        # relies on (``fm, body = parse_frontmatter(text)``) rather than a
        # second frontmatter-boundary scanner. Truncated to ``_BODY_LIMIT``
        # so one oversized page can't blow up the index footprint.
        _fm, body = parse_frontmatter(text)
        body = view(body)[: FTS5Backend._BODY_LIMIT]
        # Issue athenaeum#312: store each page's effective audience (delimited,
        # anchored) so Layer B can filter inside the query.
        audience = audience_index_string(meta)
        # Issue athenaeum#964: unlike name/tags/aliases/description above (the
        # hand-rolled ``_extract_frontmatter_fields`` scanner), ``type`` is read
        # from the REAL ``parse_frontmatter`` result the caller already has —
        # ``meta`` — via the one shared precedence resolver, so a page using
        # either the top-level or nested ``metadata:`` shape is found the
        # same way regardless of which scanner produced ``meta``.
        page_type = resolve_page_type(meta)
        # Issue athenaeum#1120 also stored a per-page ``memory_tier`` verdict
        # here, resolved once at index-build time so the unprompted-recall
        # shell hook could filter ``WHERE memory_tier = 'hot'`` without
        # reimplementing the tier cascade in shell. Issue athenaeum#1345
        # removed that filter and issue athenaeum#1514 retired the vocabulary
        # itself, so nothing resolves or stores a tier any more.
        return (
            indexed_name,
            view(name),
            view(tags),
            view(aliases),
            view(description),
            body,
            audience,
            page_type,
            surface_of(indexed_name),
        )

    def list_surface(self, cache_dir: Path, surface: str) -> list[str]:
        """Indexed names of every FTS5 row derived from *surface*, sorted.

        athenaeum#2990. An absent/unreadable index lists nothing.
        """
        if not _index_present(cache_dir):
            return []
        try:
            conn = _index_conn(cache_dir)
            try:
                rows = conn.execute(
                    "SELECT filename FROM wiki WHERE surface = ? ORDER BY filename",
                    (surface,),
                ).fetchall()
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            return []
        return [str(r[0]) for r in rows]

    def remove_surface(self, cache_dir: Path, surface: str) -> int:
        """Delete every FTS5 row derived from *surface*; return the count.

        athenaeum#2990. One ``DELETE ... WHERE surface = ?``: other surfaces'
        rows are neither re-read for content nor rewritten. The manifest
        sidecar drops this surface's entries so a still-mounted surface is
        re-indexed by the next build instead of being skipped as unchanged.
        """
        with _fts5_build_lock(cache_dir, _FTS5_LOCK_WAIT_SEC):
            removed = 0
            if _index_present(cache_dir):
                conn = _index_conn(cache_dir, read_only=False)
                try:
                    columns = {r[1] for r in conn.execute("PRAGMA table_info(wiki)")}
                    if "surface" in columns:
                        removed = conn.execute(
                            "DELETE FROM wiki WHERE surface = ?", (surface,)
                        ).rowcount
                        if conn.execute("PRAGMA table_info(wiki_shown)").fetchall():
                            conn.execute("DELETE FROM wiki_shown WHERE surface = ?", (surface,))
                    else:
                        # A pre-surface (v6) index not yet rebuilt: same derivation
                        # the build uses, applied to the filename column.
                        doomed = [
                            (rid,)
                            for rid, name in conn.execute("SELECT rowid, filename FROM wiki")
                            if surface_of(str(name)) == surface
                        ]
                        conn.executemany("DELETE FROM wiki WHERE rowid = ?", doomed)
                        removed = len(doomed)
                    conn.commit()
                finally:
                    conn.close()
            _prune_manifest_surface(cache_dir / _FTS5_MANIFEST, surface)
            return int(removed)

    def remove_pages(self, cache_dir: Path, names: Collection[str]) -> int:
        """Delete the rows of the wiki pages *names*, and their text from the file.

        For pages that became private (athenaeum#4486). A deleted row's text stays in the
        file until its space is used again, so the index is merged and rewritten.
        """
        with _fts5_build_lock(cache_dir, _FTS5_LOCK_WAIT_SEC):
            removed = 0
            if _index_present(cache_dir):
                conn = _index_conn(cache_dir, read_only=False)
                try:
                    # An index one version older has no second table.
                    second = conn.execute("PRAGMA table_info(wiki_shown)").fetchall()
                    tables = ("wiki", "wiki_shown") if second else ("wiki",)
                    for table in tables:
                        for name in names:
                            gone = conn.execute(
                                f"DELETE FROM {table} WHERE filename = ?", (name,)
                            ).rowcount
                            removed += gone if table == "wiki" else 0
                        conn.execute(f"INSERT INTO {table}({table}) VALUES('optimize')")
                    conn.commit()
                    conn.execute("VACUUM")
                finally:
                    conn.close()
            _prune_manifest(cache_dir / _FTS5_MANIFEST, frozenset(names).__contains__)
            return removed

    def build_index(
        self,
        store: storage.StorageFacade,
        cache_dir: Path,
        *,
        location: str | None = None,
        indexed_roots: Iterable[IndexedRoot] | None = None,
        incremental: bool = True,
        include_globs: Iterable[str] | None = None,
        exclude_globs: Iterable[str] | None = None,
        as_of: date | None = None,
        full_rehash_max_age_days: float = _DEFAULT_FULL_REHASH_MAX_AGE_DAYS,
        config: dict[str, Any] | None = None,
        only_files: Sequence[Path] | None = None,
        lock_wait: float = _FTS5_LOCK_WAIT_SEC,
    ) -> int:
        """Scan wiki + extra intake roots and build an FTS5 index.

        See :meth:`SearchBackend.build_index` for the full contract. Wiki
        entries are indexed with a bare filename; extra-root entries with
        ``<root_name>/<relpath>``. Incremental by default (issue athenaeum#348):
        only added/changed/removed pages are touched, keyed off a whole-file
        content-hash manifest sidecar. An as-of build (``as_of`` set, issue
        athenaeum#308) is always a full build reflecting that date's validity windows.
        ``full_rehash_max_age_days`` (issue athenaeum#373) periodically forces a full
        re-hash on the incremental path — see :meth:`SearchBackend.build_index`.

        One build at a time, across processes: a build holds the lock from reading the
        manifest to writing it, so a manifest always describes the rows beside it. One
        that does not get the lock within *lock_wait* seconds raises
        :class:`IndexBusy` and has changed nothing (athenaeum#4418).
        """
        if _kept_index(store, location, config, _index_present(cache_dir)):
            return 0
        _require_caller_for_intake(indexed_roots)
        with _fts5_build_lock(cache_dir, lock_wait):
            total = self._build_index_locked(
                store,
                cache_dir,
                location=location,
                indexed_roots=indexed_roots,
                incremental=incremental,
                include_globs=include_globs,
                exclude_globs=exclude_globs,
                as_of=as_of,
                full_rehash_max_age_days=full_rehash_max_age_days,
                config=config,
                only_files=only_files,
            )
            _save_raw_labels(config, indexed_roots, cache_dir, only_files)
            return total

    def _build_index_locked(
        self,
        store: storage.StorageFacade,
        cache_dir: Path,
        *,
        location: str | None,
        indexed_roots: Iterable[IndexedRoot] | None,
        incremental: bool,
        include_globs: Iterable[str] | None,
        exclude_globs: Iterable[str] | None,
        as_of: date | None,
        full_rehash_max_age_days: float,
        config: dict[str, Any] | None,
        only_files: Sequence[Path] | None,
    ) -> int:
        wiki_res = _wiki_at(store, location)
        db_path = cache_dir / _DB_NAME
        manifest_path = cache_dir / _FTS5_MANIFEST

        # Issue athenaeum#308: an as-of view is a historical snapshot — never diff it
        # against (or seed) the live manifest, so force a full build.
        stored = (
            _load_manifest(manifest_path) if incremental and as_of is None else None
        )
        # Incremental only when we have BOTH a prior manifest and a live DB;
        # otherwise seed with a clean full rebuild.
        #
        # Issue athenaeum#530 (M7): additionally require the on-disk DB to carry the
        # CURRENT schema version. A DB built by an older athenaeum (e.g. a
        # pre-``audience`` shape, or any DB predating the PRAGMA stamp, which
        # reads back 0) must NOT be reused: ``CREATE VIRTUAL TABLE IF NOT
        # EXISTS`` is a no-op against the old shape, so the positional INSERT
        # mismatches and every audience-filtered query hits a missing column,
        # raises ``OperationalError``, and is silently turned into empty recall.
        # A schema mismatch forces a full rebuild (the DB is unlinked and
        # recreated below), which self-heals a legacy index on the next build.
        #
        # Read the stamp ONCE into a local and reuse it for both the reuse test
        # and the warning's message below. Not a performance measure — a
        # ``PRAGMA user_version`` read costs ~91µs against a 10MB index, which
        # is nothing beside a build — but recomputing a value the same function
        # already holds is how the two-places-disagree bugs in athenaeum#1458
        # and athenaeum#1459 started, and this one is read twice in a block
        # that reasons about it.
        db_found_version = (
            self._db_schema_version(db_path) if _index_present(cache_dir) else None
        )
        db_schema_ok = db_found_version == self._SCHEMA_VERSION
        if (
            incremental
            and as_of is None
            and stored is not None
            and _index_present(cache_dir)
            and not db_schema_ok
        ):
            import logging

            logging.getLogger(__name__).warning(
                "search: FTS5 index at %s has schema version %d, expected %d — "
                "forcing a full rebuild instead of an incremental one so a "
                "stale-shaped table cannot silently break audience-filtered "
                "recall (issue athenaeum#530)",
                db_path,
                db_found_version,
                self._SCHEMA_VERSION,
            )
        # Issue athenaeum#1459: the invalidation checks themselves live in
        # ``incremental_reuse_blocker`` so the staleness preview
        # (:func:`reindex_would_change`) applies the SAME ones. Only the
        # caller policy (``incremental``, ``as_of``) is decided here. The athenaeum#530
        # warning above stays where it is — it is build-path diagnostics, not
        # invalidation logic.
        # athenaeum#4389: an index of another wiki folder, or of an unrecorded one,
        # is replaced, never updated in place.
        source = _wiki_source(wiki_res)
        do_incremental = (
            incremental
            and as_of is None
            and self.incremental_reuse_blocker(cache_dir, stored) is None
            and _fts5_source(cache_dir) == source
        )

        # Issue athenaeum#373: self-healing full-re-hash backstop. On the incremental
        # path, if the manifest has not recorded a full re-hash within the max
        # age, force one this build (``prior=None`` => every file re-read and
        # re-hashed) while STILL applying the change delta incrementally. A fresh
        # manifest preserves its stored timestamp; a full rebuild always stamps.
        #
        # Issue athenaeum#977: a manifest whose ``version`` predates the opaque-token
        # schema (``_STORE_STATS_SCHEMA_VERSION``) is folded into the SAME
        # staleness check — ``_manifest_stats``/``_scan_prior`` would already
        # report no usable prior stats for it, but treating it as ``stale``
        # explicitly also stamps a fresh ``last_full_rehash_at`` for the forced
        # re-hash this build performs, instead of silently preserving a
        # timestamp from before the schema changed.
        now = _now()
        last_rehash = _manifest_last_full_rehash(stored)
        stale = _full_rehash_due(stored, full_rehash_max_age_days, now=now)

        # Issue athenaeum#370: feed the prior manifest's stats into the scan so unchanged
        # files are stat-matched instead of re-read. A full build inserts every
        # scanned record, so it must read every file — ``prior=None`` there. A
        # stale incremental build (athenaeum#373) likewise passes ``prior=None`` to force
        # a re-hash of every file.
        policy = _policy_for_build(wiki_res.store, wiki_res.location, indexed_roots)
        prior = None
        if do_incremental and only_files is not None:
            prior = _named_prior(stored)
        elif do_incremental and not stale:
            prior = _scan_prior(stored, _load_manifest(cache_dir / _VECTOR_MANIFEST))
        partial = only_files is not None and bool(prior)
        if not partial:
            prior = _prior_under_policy(prior, stored, policy, indexed_roots)
            if _exclusions_changed(stored, config):
                prior = None
        record = {
            **_policy_record(policy, stored, partial=partial),
            **_exclusions_record(config, stored, partial=partial),
        }
        current = list(
            _scan_indexed_records(
                wiki_res.store,
                indexed_roots,
                wiki_location=wiki_res.location,
                include_globs=include_globs,
                exclude_globs=exclude_globs,
                as_of=as_of,
                prior=prior,
                config=config,
                only_files=only_files,
                policy=policy,
            )
        )
        current_hashes = {name: h for name, _p, h, _t, _m, _s in current}
        current_stats = {name: s for name, _p, _h, _t, _m, s in current}
        rehash_at = last_rehash if partial or (do_incremental and not stale) else now

        if not do_incremental:
            # The manifest goes first: a build that fails or is killed from here on
            # leaves "no manifest", so the next one is full. Readers keep the old
            # rows until the new ones replace them (athenaeum#4418).
            _manifest_state(manifest_path).delete()
            with local.sqlite_replace("wiki_index", cache_dir=cache_dir) as conn:
                conn.execute(self._CREATE_SQL)
                conn.execute(self._CREATE_SHOWN_SQL)
                self._stamp_schema_version(conn)  # issue athenaeum#530 (M7)
                conn.execute(f"CREATE TABLE {_SOURCE_TABLE} ({_SOURCE_KEY} TEXT)")
                conn.execute(f"INSERT INTO {_SOURCE_TABLE} VALUES (?)", (source,))
                inserted = self._insert(conn, current, config, _intake_prefixes(indexed_roots))
            _write_manifest(
                manifest_path,
                current_hashes,
                record,
                stats=current_stats,
                last_full_rehash_at=rehash_at,
            )
            return inserted

        # Incremental path — diff and apply only the delta.
        stored_hashes = _manifest_hashes(stored)
        added, changed, _removed = _compute_delta(current_hashes, stored_hashes)

        # The file's time is what says when the index was last brought up to date
        # with the pages. Named files alone do not do that, so it is put back.
        built_ns = local.probe(db_path).mtime_ns if partial else None
        conn = _index_conn(cache_dir, read_only=False)
        try:
            conn.execute(self._CREATE_SQL)  # defensive: table may predate a wipe
            conn.execute(self._CREATE_SHOWN_SQL)
            self._stamp_schema_version(conn)  # issue athenaeum#530 (M7): keep the stamp current
            # Judged by the rows, not by the manifest: a build killed before it wrote
            # its manifest leaves rows no manifest names, and a page that is gone or
            # private by now must not stay in the index.
            reindex = set(added) | set(changed)
            gone = [
                (rowid,)
                for rowid, name in conn.execute("SELECT rowid, filename FROM wiki")
                if name in reindex or name not in current_hashes
            ]
            conn.executemany("DELETE FROM wiki WHERE rowid = ?", gone)
            conn.executemany("DELETE FROM wiki_shown WHERE rowid = ?", gone)
            self._insert(
                conn,
                (rec for rec in current if rec[0] in reindex),
                config,
                _intake_prefixes(indexed_roots),
            )
            conn.commit()
            total = int(conn.execute("SELECT count(*) FROM wiki").fetchone()[0])
        finally:
            conn.close()
        _write_manifest(
            manifest_path,
            current_hashes,
            record,
            stats=current_stats,
            last_full_rehash_at=rehash_at,
        )
        if built_ns is not None:
            # After the manifest, and never fatal: the rows are committed, and only
            # the index reading as fresher than it is would be left.
            with contextlib.suppress(OSError, local.LocalRefusal):
                local.set_mtime("wiki_index", built_ns, cache_dir=cache_dir)
        return total

    def query(
        self,
        query: str,
        cache_dir: Path,
        *,
        n: int = 5,
        exclude: set[str] | None = None,
        wiki_store: storage.StorageFacade | None = None,
        wiki_location: str | None = None,
        as_of: date | None = None,
        type_filter: str | Sequence[str] | None = None,
        metadata_only: bool = False,
        readable: Callable[[str], bool] | None = None,
        as_shown: bool = False,
    ) -> list[tuple[str, str, float]]:
        """Query the FTS5 index. Returns ``(filename, name, score)`` triples.

        *readable* is given for a caller who may read only some of the indexed pages. It
        says, by index file name, which: only those are returned, and their scores are
        computed from those alone (:meth:`_query_readable`). ``None`` means every page.

        *as_shown* is given for a remote caller: the pages are searched and scored as
        :mod:`athenaeum.shown_text` shows them. An index from before it was made for that
        raises :class:`DegradedIndexError`.

        ``metadata_only`` (issue athenaeum#1789 cross-lane regression, tracked
        against athenaeum#1800): when ``True``, the MATCH is restricted to the
        ``name``/``tags``/``aliases``/``description`` columns via FTS5's own
        ``{col1 col2 ...}: query`` column-filter syntax — ``body`` (added by
        this same issue) is excluded from the match entirely, not merely
        down-weighted. This is a QUERY-time restriction over the existing
        index (no second table, no rebuild) so a caller can get the
        pre-athenaeum#1789 candidate SET back on demand. Default ``False``
        preserves this method's normal (body-included) behavior for every
        existing caller — this parameter is additive.

        Exists because a sweep of ``_BM25_WEIGHTS``'s body component (0.01
        through 1.0) could not, at any single value, simultaneously keep
        ``body`` visible enough for the coverage probes that need it
        (``confidentiality_rule``, ``budget_threshold_current`` — their
        answer terms exist ONLY in body) while keeping it invisible enough
        to stop a handful of pages from re-entering the ranking purely on a
        body mention (the ``person_not_repo``/``keelbridge_programme_scope``/
        ``callum_drews_last_contact`` regressions) — the two goals pull the
        same knob in opposite directions with no shared value that satisfies
        both. Excluding body outright for ONE specific caller (the hybrid
        fusion's FTS5 arm, wired in ``recall_service.recall_search``) sidesteps
        that tension instead of trying to split it: direct FTS5 recall
        (``search_backend="fts5"``) keeps full body indexing and this
        issue's coverage fix; the FTS5 list fed to the vector-backend hybrid
        fusion reverts to metadata-only ranking, matching its behavior
        before this issue landed.

        SCOPE of the sweep above, reconciled against the later direct-FTS5
        sweep in ``_BM25_WEIGHTS``'s own comment (PR athenaeum#1807): this
        docstring's claim is about the HYBRID/vector-fusion regressions
        (``ratecard_tooling_owner``, ``keelbridge_programme_scope``,
        ``callum_drews_last_contact``, the ``person_not_repo`` guard,
        measured through RRF fusion on the vector backend) — no single body
        weight cleared those while keeping the coverage probes. That is a
        SEPARATE objective from the one ``_BM25_WEIGHTS`` itself now
        satisfies: the DIRECT-fts5 disambiguation guard
        (``person_not_repo``/``repo_not_person`` via
        ``search_backend="fts5"``, no fusion) plus the same two coverage
        probes. 0.1–0.3 clears that direct-fts5 pair at both scales — this
        is exactly why lowering the class constant did not remove the need
        for ``metadata_only``: a value that works for the un-fused FTS5 path
        does not, and was not re-tested to, satisfy the fused path's tighter
        constraint.
        """
        del wiki_store, wiki_location  # FTS5 reads the pre-built index, not the wiki files
        del as_of  # athenaeum#308: FTS5 filters at build time; as-of view = as-of index
        if not _index_present(cache_dir):
            return []

        # Tokenize and filter stopwords
        terms = [
            t
            for t in re.split(r"\W+", query.lower())
            if len(t) >= 3 and t not in _STOPWORDS
        ]
        if not terms:
            return []

        # Build FTS5 MATCH expression: "word1" OR "word2" ...
        fts_query = " OR ".join(f'"{t}"' for t in terms[:8])
        if metadata_only:
            # FTS5 column-filter syntax: ``{col1 col2 ...}: <query>`` scopes
            # the MATCH to only the named columns for this one query — no
            # schema change, no second index. ``body`` is the only indexed
            # column left out; ``audience``/``type`` are UNINDEXED already
            # and never part of a column filter. The column filter binds to
            # only the SINGLE phrase/group immediately following the colon
            # (SQLite FTS5 query-syntax precedence) — without the explicit
            # parens, ``{cols}: "a" OR "b"`` restricts only ``"a"`` to those
            # columns and leaves ``"b"`` an unrestricted (all-column,
            # body-included) match, silently defeating the whole point for
            # every term but the first. Verified directly against this
            # corpus: unparenthesized, a page whose ONLY matching term was
            # in body (`policy-confidentiality`, term "engagement") still
            # matched at rank 1 despite the "restriction".
            fts_query = "{filename name tags aliases description}: (" + fts_query + ")"

        # Build exclusion clause
        exclude_clause = ""
        params: list[str] = []
        if exclude:
            placeholders = ", ".join("?" for _ in exclude)
            exclude_clause = f" AND filename NOT IN ({placeholders})"
            params = list(exclude)

        # Issue athenaeum#964: push the type predicate INSIDE the WHERE, computed BEFORE
        # ``ORDER BY rank LIMIT`` so a non-matching page can never occupy a
        # top-k slot. ``normalize_type_filter`` returns ``None`` for "no
        # filter", so an unset/blank ``type_filter`` adds no predicate at all
        # (byte-identical to pre-athenaeum#964 behavior).
        type_clause = ""
        type_params: list[str] = []
        normalized_types = normalize_type_filter(type_filter)
        if normalized_types is not None:
            placeholders = ", ".join("?" for _ in normalized_types)
            type_clause = f" AND type IN ({placeholders})"
            type_params = list(normalized_types)

        # Issue athenaeum#1789: rank by an explicitly WEIGHTED bm25() rather
        # than the bare ``rank`` column (SQLite FTS5's shorthand for
        # ``bm25(wiki)`` — every indexed column weighted 1.0). bm25's length
        # normalization is computed over the WHOLE row, so once ``body`` (a
        # column that dwarfs the others) entered the index unweighted, it
        # would systematically dilute every other column's contribution and
        # was the likeliest way to lose the ``person_not_repo``/
        # ``repo_not_person`` name-match win. Weight args are our own fixed
        # class constant (never user input), so inlining them is safe;
        # bm25()'s weight arguments are not bindable via ``?`` parameters.
        #
        # ``metadata_only`` uses this SAME weighted expression -- NOT the
        # bare ``rank`` shorthand, despite ``rank`` being the literal
        # pre-athenaeum#1789 expression this table's query path used. Bare
        # ``rank`` was tried (issue athenaeum#1789 Quine follow-up) and
        # measured to perform WORSE, not better: a develop-vs-head A/B
        # (same corpus content, same MATCH restricted to the identical five
        # columns via the column filter below) showed a document's score
        # DIFFERS between a 7-column table (develop, no ``body`` column at
        # all) and this table's 8-column shape (``body`` present but never
        # MATCHED under the filter) -- e.g. one probe's expected page
        # scored -23.2 (rank 1) on develop's schema and only -7.5 (rank 5)
        # on this schema, using the IDENTICAL bare-``rank`` expression and
        # IDENTICAL column-restricted MATCH. SQLite FTS5's bm25 statistics
        # are computed TABLE-WIDE, not query-scoped: merely adding the
        # ``body`` column to the table changes bm25's corpus-level
        # normalization for every OTHER column, whether or not a given
        # query's MATCH ever touches ``body``. This means
        # ``metadata_only``, whatever weight profile it uses, CANNOT
        # reproduce develop's ranking byte-for-byte while ``body`` lives in
        # the same FTS5 table -- doing that would require a genuinely
        # separate metadata-only table/index (a real second-index design,
        # with its own manifest/incremental-build/schema-version
        # machinery), which is out of this fix's scope. Reusing
        # ``_BM25_WEIGHTS`` is the pragmatic choice given that ceiling:
        # measured against the full probe set, it produces STRICTLY FEWER
        # vector-backend regressions than bare ``rank`` does (20 vs 28
        # (scale, probe) cases in ``_VECTOR_XFAIL``), even though neither
        # is byte-identical to develop. See ``_VECTOR_XFAIL``'s own comment
        # in ``tests/evals/test_recall_covers_grep.py`` for the full,
        # pytest-measured account of what this parameter does and does not
        # fix.
        table = self._SHOWN if as_shown else "wiki"
        if readable is not None:
            return self._query_readable(
                cache_dir,
                terms[:8],
                f"SELECT rowid FROM {table} WHERE {table} MATCH ? {exclude_clause}{type_clause} "
                "ORDER BY rowid",
                [fts_query, *params, *type_params],
                readable,
                n=n,
                table=table,
                weights={
                    column: weight
                    for column, weight in zip(
                        self._RANKED_COLUMNS, self._BM25_WEIGHTS, strict=True
                    )
                    if not (metadata_only and column == "body")
                },
            )
        score_expr = f"bm25({table}, " + ", ".join(str(w) for w in self._BM25_WEIGHTS) + ")"
        conn = _index_conn(cache_dir)
        try:
            if as_shown:
                conn.execute("BEGIN")  # one state of the index for both reads
                self._add_shown_rows(conn)
            cursor = conn.execute(
                f"SELECT filename, name, {score_expr} AS score FROM {table} "
                f"WHERE {table} MATCH ? {exclude_clause}{type_clause} "
                f"ORDER BY score LIMIT ?",
                [fts_query, *params, *type_params, n],
            )
            return [(row[0], row[1], row[2]) for row in cursor.fetchall()]
        except LookupError as exc:
            raise DegradedIndexError(f"the FTS5 index could not be read ({exc})") from exc
        except sqlite3.OperationalError:
            return []
        finally:
            conn.close()

    def _query_readable(
        self,
        cache_dir: Path,
        terms: Sequence[str],
        match_sql: str,
        match_params: Sequence[str],
        readable: Callable[[str], bool],
        *,
        n: int,
        weights: Mapping[str, float],
        table: str = "wiki",
    ) -> list[tuple[str, str, float]]:
        """The first *n* readable rows of *match_sql*, scored over the readable pages.

        SQLite's ``bm25()`` always takes the number of rows, their average length and
        the number of rows with each word from the whole table. This is the same formula
        added up in the same order, over the rows whose file name is *readable*; with
        every row readable the scores are those of ``bm25()``. *weights* has the columns
        *match_sql* looks at, in table order, each with its weight.

        Raises :class:`DegradedIndexError` when the index does not give the numbers:
        there is no other score to fall back on.
        """
        conn = _index_conn(cache_dir)
        try:
            conn.execute("BEGIN")  # one state of the index for all the reads below
            if table == self._SHOWN:
                self._add_shown_rows(conn)
            names = {
                rowid: name
                for rowid, name in conn.execute(f"SELECT rowid, filename FROM {table}")
                if readable(name)
            }
            matched = [row[0] for row in conn.execute(match_sql, match_params) if row[0] in names]
            if not matched:
                return []
            sizes = {
                rowid: _fts5_row_tokens(size)
                for rowid, size in conn.execute(f"SELECT id, sz FROM {table}_docsize")
                if rowid in names
            }
            average = sum(sizes[rowid] for rowid in names) / len(names)
            scores = dict.fromkeys(matched, 0.0)
            for hits in _fts5_phrase_hits(conn, terms, weights, names, table):
                idf = math.log((len(names) - len(hits) + 0.5) / (len(hits) + 0.5))
                if idf <= 0.0:
                    idf = 1e-6  # as bm25() does for a word in more than half of the rows
                for rowid in matched:
                    freq = hits.get(rowid, 0.0)
                    length = 1 - _BM25_B + _BM25_B * sizes[rowid] / average
                    scores[rowid] += idf * (
                        (freq * (_BM25_K1 + 1.0)) / (freq + _BM25_K1 * length)
                    )
            best = heapq.nsmallest(n, matched, key=lambda rowid: -scores[rowid])
            title = f"SELECT name FROM {table} WHERE rowid = ?"
            return [
                (names[rowid], conn.execute(title, (rowid,)).fetchone()[0], -scores[rowid])
                for rowid in best
            ]
        except (sqlite3.Error, ArithmeticError, LookupError, TypeError, ValueError) as exc:
            raise DegradedIndexError(f"the FTS5 index could not be scored ({exc})") from exc
        finally:
            conn.close()

    def _add_shown_rows(self, conn: sqlite3.Connection) -> None:
        """Give *conn* the table :attr:`_SHOWN` when the index is one version older.

        That one has the same rows without it, so the table is made for this connection,
        until the next full build writes it once for all. What is not a page of the wiki is
        left out until then: the index does not say which folders hold notes not compiled yet.
        """
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == self._SCHEMA_VERSION:
            return
        if version != self._VERSION_WITHOUT_SHOWN:
            raise LookupError(f"it has version {version}, not {self._SCHEMA_VERSION}")
        conn.execute(self._CREATE_SHOWN_SQL.replace("EXISTS ", "EXISTS temp."))
        insert = self._INSERT_SHOWN_SQL.replace("INTO ", "INTO temp.")
        for rowid, filename, *texts, body, audience, kind, surface in conn.execute(
            "SELECT rowid, * FROM wiki"
        ).fetchall():
            if "/" in filename:
                continue
            if len(body) >= self._BODY_LIMIT:  # the last word can be a part of one
                body = body[: max(body.rfind(" "), body.rfind("\n")) + 1]
            shown = [searched_text(text) for text in (*texts, body)]
            conn.execute(insert, (rowid, filename, *shown, audience, kind, surface))

    def candidates_by_type(self, cache_dir: Path, entity_type: str) -> list[str]:
        """Return every indexed filename whose ``type`` column equals *entity_type*.

        Issue athenaeum#965 (AC amendment 3): the ENUMERATION primitive's read of
        the converged filterable-metadata store this class builds — the SAME
        ``type UNINDEXED`` column :meth:`query`'s ``type_filter`` predicate
        already applies. A plain indexed ``WHERE``, never routed through FTS5
        ``MATCH``/BM25 ranking — enumeration must not go through query-text
        ranking at all. Returns filenames only, sorted for a deterministic
        base ordering before :mod:`athenaeum.enumeration` applies its own
        sort key: per-page frontmatter (needed for predicate evaluation, the
        caller-named sort key, and output field selection) is read by the
        caller from the resolved on-disk path — this table does not, and per
        the issue's "no new index structures" constraint must not, carry
        arbitrary frontmatter fields.

        A missing/unreadable DB returns ``[]`` rather than raising; the
        caller is responsible for ensuring the index exists via
        :meth:`build_index` first.
        """
        if not _index_present(cache_dir):
            return []
        try:
            conn = _index_conn(cache_dir)
        except (sqlite3.Error, OSError):
            return []
        try:
            rows = conn.execute(
                "SELECT filename FROM wiki WHERE type = ? ORDER BY filename",
                (entity_type,),
            ).fetchall()
        except sqlite3.Error:
            return []
        finally:
            conn.close()
        return [str(r[0]) for r in rows]

    def expired_candidates_by_type(
        self,
        wiki_store: storage.StorageFacade,
        cache_dir: Path,
        entity_type: str,
        *,
        wiki_location: str | None = None,
        indexed_roots: Iterable[IndexedRoot] | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[str]:
        """Entity pages of *entity_type* that are listed though the index leaves them out.

        Issue athenaeum#3321. ``recall`` applies the athenaeum#308 validity
        window at index build: a page whose ``valid_until`` is in the past
        never enters the ``wiki`` table. On an entity page (a company, a
        person) that date usually records when a RELATIONSHIP ended, not
        when the entity stopped existing, so enumeration lists such a page
        anyway. :meth:`candidates_by_type` cannot return it, because it
        reads that table, and this method supplies the rest.

        The same goes for a page the ``recall`` globs leave out of the index: the globs
        say what ``recall`` finds, not which entities exist, so it is listed while its
        ``valid_until`` has not passed (athenaeum#4447).

        Only files the index does not hold are read, through the same
        file-set rules the index scan applies (:func:`_wiki_page_kept`,
        :func:`_extra_page_kept`, the raw-intake relevance gate). A file is
        returned when :func:`_index_exclusion_reason` gives ``"expired"``,
        or ``None`` (a page the index should hold but does not yet).
        Deprecated, PII-flagged and embedding-excluded pages stay out, the
        same as from the index. Type matching uses
        :func:`~athenaeum.models.resolve_page_type`, the value the index's
        ``type`` column stores. Names come back in the index's own format,
        sorted, so the caller resolves them exactly as it resolves
        :meth:`candidates_by_type`'s.

        A missing or unreadable DB returns ``[]``, matching
        :meth:`candidates_by_type`: with no index there is no way to tell
        which files it leaves out.
        """
        wiki_res = _wiki_at(wiki_store, wiki_location)
        wiki_dir = wiki_res.store.directory("wiki", location=wiki_res.location)
        if not _index_present(cache_dir):
            return []
        try:
            conn = _index_conn(cache_dir)
        except (sqlite3.Error, OSError):
            return []
        try:
            indexed = {str(r[0]) for r in conn.execute("SELECT filename FROM wiki")}
        except sqlite3.Error:
            return []
        finally:
            conn.close()

        roots: dict[str, Path] = {"wiki": wiki_dir}
        indexed_surfaces: list[tuple[str, str, bool]] = []
        for i, item in enumerate(indexed_roots or ()):
            spec = as_indexed_surface(item)
            if not local.probe(spec.root).is_dir:
                continue
            surface = f"extra{i}"
            roots[surface] = spec.root
            indexed_surfaces.append(
                (surface, spec.prefix, bool(getattr(spec, "intake", False)))
            )
        store = ScanStore(wiki_dir, roots)
        include, exclude = resolve_index_globs(config)

        def _listable(name: str, data: bytes) -> tuple[str, bool]:
            """``(text, listable)`` for one unindexed file's bytes."""
            text = data.decode("utf-8", errors="replace")
            meta, _ = parse_frontmatter(text)
            if not meta or resolve_page_type(meta) != entity_type:
                return text, False
            reason = _index_exclusion_reason(meta, config=config)
            return text, reason is None or (
                reason == "expired" and _passes_globs(name, include, exclude)
            )

        found: list[str] = []
        _wiki_current, wiki_contents = _scan_surface(
            store,
            "wiki",
            keep=lambda rel: rel not in indexed and _wiki_page_kept(rel, None, None),
        )
        for key, data in wiki_contents.items():
            if _listable(key.key, data)[1]:
                found.append(key.key)

        policy = None
        if any(is_intake for _s, _n, is_intake in indexed_surfaces):
            try:
                policy = _load_intake_relevance_policy(
                    wiki_res.store, location=wiki_res.location
                )
            except storage.AccessDenied:  # nothing to check them by: list no note
                indexed_surfaces = [item for item in indexed_surfaces if not item[2]]
        if policy is not None and policy.problem is not None:
            indexed_surfaces = [item for item in indexed_surfaces if not item[2]]
        relevance_policy = policy.rules if policy is not None else None
        for surface, root_name, is_intake in indexed_surfaces:

            def _keep(rel: str, _root: str = root_name, _intake: bool = is_intake) -> bool:
                return f"{_root}/{rel}" not in indexed and _extra_page_kept(
                    rel, _root, _intake, None, None
                )

            _current, contents = _scan_surface(store, surface, keep=_keep)
            for key, data in contents.items():
                text, listable = _listable(f"{root_name}/{key.key}", data)
                if not listable:
                    continue
                if is_intake and relevance_policy is not None:
                    from athenaeum.relevance_policy import gate_raw_content

                    if gate_raw_content(relevance_policy, text).drops:
                        continue
                found.append(f"{root_name}/{key.key}")
        return sorted(found)


# ---------------------------------------------------------------------------
# Exact-name rescue for ``access: personal`` pages (issue athenaeum#1967, AC3)
# ---------------------------------------------------------------------------


def find_personal_page_by_exact_name(
    query: str,
    cache_dir: Path,
    store: storage.StorageFacade | None = None,
    *,
    location: str | None = None,
    shown_as: Callable[[Any], Any] | None = None,
) -> tuple[str, str, str | None] | None:
    """Exact-name rescue for ``access: personal`` pages (issue athenaeum#1967).

    **Why this exists.** The athenaeum#1967 omission is a RANKING
    effect, not a filter: :meth:`FTS5Backend.query`'s weighted ``bm25()``
    expression (``_BM25_WEIGHTS``, this class, body weighted 0.15x against
    1.0x for every other column — see that constant's own comment for the
    measured tension that sets it there) can score a page whose name-match
    signal lives mostly in ``body`` far below where RAW (unweighted)
    ``bm25(wiki)`` — what an operator running a direct SQL query, or the
    scan-on-query :class:`KeywordBackend`, effectively sees — would rank it;
    the vector backend's pure embedding distance independently ranks a
    short proper-noun query poorly on its own (this module's docstring,
    "Three backends" paragraph) for the same underlying reason the hybrid
    FTS5+vector fusion design exists at all. Neither is a bug in the
    filtering sense — both are documented, deliberate ranking trade-offs —
    but together they can bury a page arbitrarily far past any ``top_k``
    cutoff.

    The operator's ruling (occam:disposition, 2026-10-05) settles AC3
    directly against that finding: ``access: personal`` pages must be
    reachable BY NAME in default recall regardless of what the ranking
    pipeline does to everyone else. This function is that narrow escape
    hatch — consulted ALONGSIDE normal ranking, never instead of it:

    - Scope is ONLY ``access: personal``. ``open``/``internal``/
      ``confidential`` pages are UNTOUCHED — their reachability is decided
      exactly as it was before this issue, so a page carrying a
      ``confidential`` TAG (as athenaeum#1967's own fixture does, alongside
      ``access: personal``) gets no special treatment from this function at
      all — only the ``access:`` LEVEL matters here, never
      a tag.

    **Cost.** A single equality scan over the FTS5 ``name`` column of the
    ALREADY-BUILT index (``wiki`` is an FTS5 virtual table, so ``WHERE
    name = ?`` is a content-table scan, not an index-assisted lookup — no
    ``MATCH``/BM25 ranking, no filesystem walk over the corpus). Measured at
    ~17ms at 50k rows, so cheap in practice even though it is not O(1).
    Matched candidates are then re-checked against FRESH on-disk
    frontmatter (the same Layer-C discipline every other read path in this
    repo follows), so a stale index entry can never resurrect a page whose
    ``access:`` has since changed.

    Returns ``(filename, name, page_type)`` for the first candidate whose
    FRESH frontmatter has ``access: personal``, or ``None`` when: no FTS5
    index exists yet at *cache_dir* (e.g. a vector-only deployment that has
    never run ``athenaeum reindex`` — the module docstring's "built
    unconditionally by session-start-recall.sh" invariant covers every real
    deployment, so this is a graceful degrade, not an error), *query* is
    blank, no exact ``name`` match exists, or the matched page's access
    level is not ``personal``, or the matched page carries a
    page-level ``embedded: false`` override.

    **The ``embedded: false`` re-check is load-bearing, not belt-and-braces**
    (issue athenaeum#716). This function reads the ALREADY-BUILT FTS5 index,
    and a fold tombstones its source *without* rebuilding that index — so a
    page tombstoned since the last ``reindex`` still has a live row here. The
    fresh-frontmatter pass above re-checks ``access:`` for exactly this class
    of staleness; a tombstone needs the same treatment, and needs it MORE,
    because this function's result is **prepended** by its callers
    (:func:`athenaeum.recall_service.recall_search`,
    :mod:`athenaeum._cmd_query`) ahead of every backend hit, bypassing the
    index-build exclusion that keeps a tombstone out of normal recall. Without
    this check, folding an ``access: personal`` page would leave it reachable
    by exact name until the next reindex — i.e. NOT "invisible to recall",
    which athenaeum#716 requires unconditionally. ``page_type`` is the matched page's resolved
    ``type:`` (or ``None``), so a caller enforcing an explicit ``type=``
    filter can decline the rescue when it would violate that filter.
    """
    if not _index_present(cache_dir):
        return None
    normalized = query.strip()
    if not normalized:
        return None
    try:
        conn = _index_conn(cache_dir)
    except (sqlite3.Error, OSError):
        return None
    try:
        rows = conn.execute(
            "SELECT filename FROM wiki WHERE name = ?1 COLLATE NOCASE",
            (normalized,),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    if store is None:  # no store reads as unreadable pages: no rescue
        return None
    wiki_res = _wiki_at(store, location)
    wiki_dir = wiki_res.store.directory("wiki", location=wiki_res.location)
    for (filename,) in rows:
        if not isinstance(filename, str):
            continue  # pragma: no cover - defensive: column is always TEXT
        try:
            raw = dir_view(wiki_dir).files.read(filename)
            if raw is None:
                continue
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
            continue
        fm, _ = parse_frontmatter(text)
        if parse_access(fm) != "personal":
            continue
        if shown_as is not None and shown_as(fm.get("name")) != fm.get("name"):
            continue  # not the name this caller sees
        # Issue athenaeum#716: a page-level ``embedded: false`` override (a fold
        # tombstone, or athenaeum#718's cold-tier demotion) is excluded from
        # every index and invisible to recall. The FTS5 row read above can
        # predate the override, and this function's result is PREPENDED by its
        # callers ahead of every backend hit -- so the override must be
        # re-checked here against fresh frontmatter, exactly like ``access:``
        # is, or the rescue would resurrect a tombstone past the index-build
        # exclusion. See this function's docstring.
        if page_embedding_disabled(fm):
            continue
        name_raw = fm.get("name")
        name = str(name_raw) if name_raw else Path(filename).stem
        return filename, name, resolve_page_type(fm) or None
    return None


def page_aliases(
    frontmatter: Mapping[str, object], config: dict[str, object] | None = None
) -> list[str]:
    """The ``aliases:`` of a page that a reader of that page may be told.

    ``[]`` when the install's storage rules place ``aliases`` of this page type
    somewhere other than the page: such a field is not read from the page.
    """
    raw = frontmatter.get("aliases")
    values = raw if isinstance(raw, list) else [raw]
    aliases = [" ".join(v.split()) for v in values if isinstance(v, str) and v.strip()]
    if aliases and route_for(
        resolve_page_type(dict(frontmatter)) or None, "aliases", config=config
    ).targets:
        return []
    return aliases


def _exact_name_candidates(
    query: str, cache_dir: Path, keep: Callable[[str], bool] | None = None
) -> list[str]:
    """Indexed pages whose name is *query*, or whose name or aliases hold it as a phrase.

    A candidate only: the index joins every alias into one string, so the caller
    compares each one with the page's own frontmatter. With *keep*, the candidates and
    their order are those of an index of the pages it answers true for; when that order
    cannot be computed there are none.
    """
    phrase = '{name aliases}: "' + query.replace('"', '""') + '"'
    try:
        conn = _index_conn(cache_dir)
    except (sqlite3.Error, OSError):
        return []
    try:
        rows = conn.execute(
            "SELECT filename FROM wiki WHERE name = ? COLLATE NOCASE", (query,)
        ).fetchall()
        if keep is None:
            rows += conn.execute(
                "SELECT filename FROM wiki WHERE wiki MATCH ? ORDER BY rank LIMIT ?",
                (phrase, 50),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    names = [row[0] for row in rows if isinstance(row[0], str)]
    if keep is not None:
        try:
            ranked = FTS5Backend()._query_readable(
                cache_dir,
                [query],
                "SELECT rowid FROM wiki WHERE wiki MATCH ? ORDER BY rowid",
                [phrase],
                keep,
                n=50,
                weights={"name": 1.0, "aliases": 1.0},  # as ``rank`` weighs them
            )
        except DegradedIndexError:
            return []
        names = [name for name in names if keep(name)] + [hit[0] for hit in ranked]
    return list(dict.fromkeys(names))


def promote_exact_name_hits(
    hits: list[tuple[str, str, float]],
    query: str,
    cache_dir: Path,
    read_frontmatter: Callable[[str], Mapping[str, object] | None],
    *,
    limit: int,
    types: Sequence[str] | None = None,
    config: dict[str, object] | None = None,
    keep: Callable[[str], bool] | None = None,
) -> list[tuple[str, str, float]]:
    """*hits* with each page that *query* names exactly moved, or added, to the front.

    Ranking scores words, so a page called exactly what was asked for, or known by
    that alias, can sort below pages that share one word or none. Pages whose
    ``name`` equals *query* come first, then pages with an alias equal to it, then
    *hits* in their own order. A query of one word is left to ranking: a single
    word is as often a topic or a first name shared by many as it is a name.

    *read_frontmatter* reads one hit's page as the caller, ``None`` when it
    cannot; the index row is never taken as proof. A tombstoned page, a page
    outside *types* or of a class that is not recallable, and an ``access:
    confidential`` page (athenaeum#1967: recall by name does not lift those) are
    left where ranking put them, and so is one *keep* answers false for. Within the
    name group and the alias group, pages ranking returned keep their ranked order and
    the rest follow. No FTS5 index means no change. The result
    is no longer than the longer of *hits* and *limit*.
    """
    wanted = name_key(query)
    if len(wanted.split()) < 2 or not _index_present(cache_dir):
        return hits
    by_name: list[tuple[str, str, float]] = []
    by_alias: list[tuple[str, str, float]] = []
    present = {hit[0]: hit for hit in hits}
    top_score = hits[0][2] if hits else 0.0
    ranked = {hit[0]: rank for rank, hit in enumerate(hits)}
    gated = storage_policy_configured(config)
    spelled = " ".join(unicodedata.normalize("NFC", query).split())
    for filename in _exact_name_candidates(spelled, cache_dir, keep):
        fm = read_frontmatter(filename)
        if not fm or page_embedding_disabled(dict(fm)):
            continue
        if parse_access(dict(fm)) == "confidential":
            continue
        if gated and not is_recallable(str(fm.get("type") or ""), config):
            continue
        if types is not None and resolve_page_type(dict(fm)) not in types:
            continue
        name = str(fm.get("name") or Path(filename).stem)
        if name_key(name) == wanted:
            bucket = by_name
        elif wanted in {name_key(a) for a in page_aliases(fm, config)}:
            bucket = by_alias
        else:
            continue
        bucket.append(present.get(filename, (filename, name, top_score)))
    for bucket in (by_name, by_alias):
        bucket.sort(key=lambda hit: ranked.get(hit[0], len(ranked)))
    first = by_name + by_alias
    if not first:
        return hits
    taken = {hit[0] for hit in first}
    return (first + [hit for hit in hits if hit[0] not in taken])[: max(len(hits), limit)]


# ---------------------------------------------------------------------------
# Vector backend (chromadb)
# ---------------------------------------------------------------------------

_VECTOR_DIR = "wiki-vectors"
_VECTOR_COLLECTION = "wiki"
#: The directory kind of ``<cache_dir>/wiki-vectors`` (:data:`_VECTOR_DIR`).
_VECTOR_KIND = "wiki_vectors"

# Issue athenaeum#1816: chromadb's `SharedSystemClient` keys its process-global
# `_identifier_to_system` cache by persist directory (i.e. by *this backend's*
# own `vector_dir` -- see `chromadb.api.client.SharedSystemClient`), and
# `clear_system_cache()` unconditionally replaces the WHOLE dict, not just the
# caller's own entry. A north-star grid worker running `--search-backend
# vector` with `--workers > 1` therefore raced: worker A opens a
# `PersistentClient` for its own `wiki-vectors` path (registering it under
# `_identifier_to_system[A_path]`), then worker B's concurrent `build_index`
# call clears the cache for an unrelated path B -- evicting A's entry too --
# and A's next access to `SharedSystemClient._system` (a bare `dict[key]`,
# no `.get`) raises `KeyError: 'A_path'`. That is exactly the observed
# abort: a `KeyError`/`FileNotFoundError` whose message is a worker's OWN
# `wiki-vectors` cache path. This lock serializes only the
# clear-cache-then-acquire-client window (never the embedding/query work
# after a collection handle is in hand), so it closes the race without
# serializing the expensive part of a build across workers.
_VECTOR_CLIENT_LOCK = threading.Lock()
# A build-generation token written into the collection dir on every completed
# build_index (issue athenaeum#489). A long-lived server process reads it before each
# query; when it changes, the process's chromadb SharedSystemClient cache is
# stale (an out-of-process reindex replaced the on-disk collection) and must be
# cleared so the next open re-reads the true on-disk state instead of serving
# degraded/None-yielding results from the pinned old handle.
_VECTOR_GENERATION = ".generation"

# Issue athenaeum#3425: Chroma's ``PersistentClient`` is single-process by
# design, yet several processes (MCP ``serve`` instances, ``ingest``, the recall
# hook) write the one collection under ``<cache_dir>/wiki-vectors``.
# ``_VECTOR_CLIENT_LOCK`` above only serialises threads inside ONE process.
# Concurrent cross-process writers corrupted the HNSW segment (an unbounded
# sparse ``link_lists.bin``, readers segfaulting in the native bindings). Every
# write path therefore holds an exclusive ``flock`` on this file, in the cache
# dir, for its whole write section (see ``_vector_write_lock``).
_VECTOR_WRITE_LOCK = ".vector-write.lock"
# Runaway-size guard: HNSW never reclaims tombstoned elements, and a corrupted
# segment's ``link_lists.bin`` balloons far past ``data_level0.bin``. In a
# healthy segment the link lists are a small fraction of the level-0 data.
# Past this ratio (of ALLOCATED bytes -- the file is sparse) and above the
# absolute floor, the incremental path is abandoned for a full rebuild.
_VECTOR_RUNAWAY_RATIO = 4.0
_VECTOR_RUNAWAY_FLOOR_BYTES = 64 * 1024 * 1024


def _vector_dir_present(cache_dir: Path) -> bool:
    """Whether the vector collection directory exists under *cache_dir*.

    Every read path asks first: handing the directory to chromadb creates it.
    """
    return local.probe(Path(cache_dir) / _VECTOR_DIR).is_dir


def _open_client(chromadb: Any, cache_dir: Path) -> Any:
    """A chromadb ``PersistentClient`` over the vector directory under *cache_dir*."""
    return local.handoff(_VECTOR_KIND, cache_dir=cache_dir).call(
        chromadb.PersistentClient, path=local.HANDOFF_PATH
    )


def _record_vector_failure(cache_dir: Path, event: str, exc: BaseException) -> None:
    """Put a vector failure where ``doctor``, ``status`` and the hook notice see
    it. Only the exception's class is kept: its message can quote query text.

    ``chromadb`` simply not installed is the supported keyword-only setup and
    records nothing; installed but failing to import is a failure.
    """
    if isinstance(exc, ImportError):
        try:
            if importlib.util.find_spec("chromadb") is None:
                return
        except (ImportError, ValueError):
            return
    cause = exc.__cause__ or exc
    record_degradation(
        Path(cache_dir),
        "vector-index",
        event,  # type: ignore[arg-type]
        type(cause).__name__,
    )


def _mark_unindexed(manifest_path: Path, ids: Sequence[str]) -> None:
    """Rewrite the manifest so it vouches for none of *ids*, keeping the rest.

    Each gets an empty hash, which matches no page: the next build redoes a page
    that exists and deletes one that does not. A manifest that cannot be
    written is left alone; :func:`_publish_manifest` reports that.
    """
    if not ids:
        return
    try:
        state = _manifest_state(manifest_path)
        found = state.get()
        if found is None or not isinstance(found.value, dict):
            return
        manifest = dict(found.value)
        manifest["hashes"] = {**manifest.get("hashes", {}), **dict.fromkeys(ids, "")}
        stats = manifest.get("stats")
        if isinstance(stats, dict):
            manifest["stats"] = {k: v for k, v in stats.items() if k not in set(ids)}
        state.put(manifest, expect=ANY, sort_keys=False)
    except (OSError, ValueError, local.LocalRefusal):
        return


def _publish_manifest(
    cache_dir: Path,
    built_at: float | None,
    hashes: dict[str, str],
    extra: dict[str, Any],
    *,
    stats: dict[str, tuple[str, str]],
    last_full_rehash_at: float | None,
    partial: bool = False,
) -> None:
    """Record a finished vector build (an atomic replace of the manifest).

    *built_at* is ``None`` for an as-of view, which says nothing about the live
    pages. A write that fails is reported, not raised: the index is built, and
    raising would have every later start embed everything again. A *partial*
    build, of named files only, is given the earlier *built_at* and clears no
    recorded failure.
    """
    stamp = {} if built_at is None else {MANIFEST_BUILT_AT: built_at}
    try:
        _write_manifest(
            cache_dir / _VECTOR_MANIFEST,
            hashes,
            {**extra, **stamp},
            stats=stats,
            last_full_rehash_at=last_full_rehash_at,
        )
    except (OSError, local.LocalRefusal) as exc:
        if built_at is None and not partial:
            raise
        if built_at is None:
            return  # no earlier build on record: the next one lists everything
        record_unrecorded_build(cache_dir, type(exc).__name__, built_at)
        return
    if built_at is not None and not partial:
        clear_vector_failures(cache_dir)


def vector_refresh_needed(cache_dir: str | Path, newest_source_mtime: float) -> bool:
    """Whether the vector index must be rebuilt, judged only by what a successful
    build records: never by the age of the index files, which a failed build
    also touches.
    """
    cache = Path(cache_dir)
    if not _vector_dir_present(cache):
        return True
    for row in unresolved_vector_failures(cache):
        if row["event"] != "vector_refresh_failed":
            continue
        indexed_at = row.get("indexed_at")
        if isinstance(indexed_at, (int, float)):
            # Indexed but not recorded: wait for the pages to change.
            return int(indexed_at) <= newest_source_mtime
        return True
    # athenaeum#4389: the FTS5 index, built first, names another wiki folder.
    source = _fts5_source(cache)
    if source is not None and vector_source(cache) != source:
        return True
    built = vector_built_at(cache)
    return built is None or int(built) <= newest_source_mtime


def vector_index_count(cache_dir: str | Path) -> int | None:
    """How many records the vector index under *cache_dir* holds (athenaeum#3361).

    ``None`` when there is no vector index or it cannot be read (no ``chromadb``, no
    ``wiki`` collection, a store another process is rewriting). Read-only; for the
    Claude Code session-start freshness line, which only reports the number.
    """
    cache = Path(cache_dir)
    if not _vector_dir_present(cache):
        return None
    try:
        import chromadb

        with _VECTOR_CLIENT_LOCK:
            client = _open_client(chromadb, cache)
            return int(client.get_collection(_VECTOR_COLLECTION).count())
    except Exception:  # noqa: BLE001 - chromadb's exception classes move across releases
        return None


@contextlib.contextmanager
def _vector_write_lock(cache_dir: Path, wait: float | None = None) -> Iterator[None]:
    """Hold a cross-process exclusive ``flock`` for a vector-collection write.

    Blocking: a second writer (another process, or another thread -- each
    acquisition opens its own file description) waits for the first to finish.
    With *wait*, it gives up after that many seconds and raises :class:`IndexBusy`.
    The kernel drops the lock if the holder dies, so there is no stale-lock
    state to recover. Not re-entrant: never nest.
    """
    if wait is None:
        with local.lock("vector_write_lock", cache_dir=cache_dir):
            yield
        return
    deadline = time.monotonic() + wait
    while True:
        with local.try_lock("vector_write_lock", cache_dir=cache_dir) as held:
            if held:
                yield
                return
        if time.monotonic() >= deadline:
            raise IndexBusy(
                "another process is building the vector index; it was not refreshed"
            )
        time.sleep(0.05)


def _segment_allocated(cache_dir: Path, segment: str) -> dict[str, int]:
    """Bytes allocated on disk per file in one vector segment (``st_blocks``, not ``st_size``).

    HNSW's ``link_lists.bin`` is a sparse file, so ``st_size`` is meaningless
    for the runaway guard. Storage reports them (``dir_info`` with ``child``).
    """
    listing = local.dir_info(_VECTOR_KIND, cache_dir=cache_dir, child=segment)
    return {c.name: c.allocated_bytes for c in listing.children}


def _runaway_segment_reason(vector_dir: Path) -> str | None:
    """Describe a runaway HNSW segment under *vector_dir*, or ``None`` (athenaeum#3425).

    Compares allocated ``link_lists.bin`` against allocated ``data_level0.bin``
    in each segment dir. Cheap: a few ``stat`` calls, no collection is opened.
    """
    listing = local.dir_info(_VECTOR_KIND, cache_dir=Path(vector_dir).parent)
    children = [vector_dir / c.name for c in listing.children if c.is_dir]
    for seg in children:
        sizes = _segment_allocated(Path(vector_dir).parent, seg.name)
        links = sizes.get("link_lists.bin", 0)
        if links <= _VECTOR_RUNAWAY_FLOOR_BYTES:
            continue
        base = sizes.get("data_level0.bin", 0)
        if links > _VECTOR_RUNAWAY_RATIO * max(base, 1):
            return (
                f"segment {seg.name}: link_lists.bin allocates {links} bytes "
                f"against {base} for data_level0.bin"
            )
    return None


#: The vector manifest's word that every page is embedded as a remote caller is shown it.
_AS_SHOWN_KEY = "embedded_as_shown"


def backend_for_shown_pages(name: str, cache_dir: Path) -> str:
    """The backend that answers a remote caller where *name* is configured.

    Each index has to be made of the pages as they are shown, which one from an earlier
    version is not. Until the next build the next simpler backend answers; ``keyword`` reads
    the pages themselves.
    """
    if name not in ("vector", "fts5"):
        return name
    if name == "vector" and _vector_dir_present(cache_dir):
        if (_load_manifest(cache_dir / _VECTOR_MANIFEST) or {}).get(_AS_SHOWN_KEY):
            return name
        name = "fts5"
    if _index_present(cache_dir):
        found = FTS5Backend._db_schema_version(cache_dir / _DB_NAME)
        if found not in (FTS5Backend._SCHEMA_VERSION, FTS5Backend._VERSION_WITHOUT_SHOWN):
            return "keyword"
    return name


class DegradedIndexError(RuntimeError):
    """The vector index returned a degenerate (non-ranked) result set (athenaeum#489).

    A collection that yields every neighbour at an identical distance is not
    ranking — it is a degraded/unavailable index (the pre-reindex failure mode
    that returned six unrelated pages all at ``score: 1.5``). Surfacing this as
    an explicit, actionable error is required by athenaeum#489 so the silent failure —
    confidently-formatted, completely wrong results with no signal — can never
    reach the caller as if it were a real ranked answer.

    Also raised when the FTS5 index does not give the numbers that scoring over the
    pages one caller may read needs.
    """


def _read_generation(vector_dir: Path) -> str | None:
    """Return the collection's build-generation token, or ``None`` if absent."""
    try:
        token = local.text("wiki_vectors_generation", cache_dir=Path(vector_dir).parent).read()
    except OSError:
        return None
    return None if token is None else token.strip()


def _write_generation(vector_dir: Path) -> None:
    """Stamp a fresh build-generation token into *vector_dir* (issue athenaeum#489).

    Called at the end of every completed build_index. A new random token per
    build guarantees a running server observes the change and re-opens its
    stale handle, even for an incremental rebuild that changed the collection
    in place (same path, same collection name).
    """
    import uuid

    try:
        local.text("wiki_vectors_generation", cache_dir=Path(vector_dir).parent).write(
            uuid.uuid4().hex
        )
    except OSError:  # pragma: no cover - best-effort stamp; a missing stamp
        # only degrades to the pre-athenaeum#489 "no auto-reopen" behaviour, never worse.
        pass


def _hits_from_query_results(
    results: dict[str, Any],
    n: int,
    *,
    type_narrowed: bool = False,
    readable: Callable[[str], bool] | None = None,
) -> list[tuple[str, str, float]]:
    """Turn a chromadb ``collection.query`` result into ranked recall hits.

    Pure/deterministic so it is unit-testable without chromadb (issue athenaeum#489).
    Two hardenings over the pre-athenaeum#489 inline loop:

    - **No ``NoneType`` crash (AC4).** A stale/corrupt collection can return a
      ``None`` metadata entry (or a ``None`` ``metadatas`` list); every access
      is guarded so ``'NoneType' object has no attribute 'get'`` can never
      reach the caller — a missing metadata degrades to an empty dict.
    - **Degenerate result sets surface explicitly (AC3).** When two or more
      neighbours come back at an identical distance, the index is not ranking;
      raise :class:`DegradedIndexError` instead of returning flat-scored,
      confidently-wrong hits.

    ``type_narrowed`` (issue athenaeum#964): ``True`` when the caller applied a
    ``where`` type predicate that can legitimately shrink the candidate set to
    a handful of rows (a rare class, e.g. 2 live pages). A tiny, genuinely
    ranked result set commonly ties at the same rounded distance by
    coincidence, not because the index is degraded — the AC3 guard above was
    built to catch a *global, unfiltered* query returning uniformly flat
    scores, not a legitimately narrow one. Skips the guard in that case only;
    an unfiltered (or exclude-only) query is checked exactly as before.

    With ``readable``, the first *n* results it answers true for are the result set, for
    the check as for the hits.
    """
    ids_rows = results.get("ids") or []
    if not ids_rows or not ids_rows[0]:
        return []
    id_row = ids_rows[0]
    meta_rows = results.get("metadatas") or []
    meta_row = meta_rows[0] if meta_rows else []
    dist_rows = results.get("distances") or []
    dist_row = dist_rows[0] if dist_rows else []

    distances = [dist_row[i] if i < len(dist_row) else 0.0 for i in range(len(id_row))]
    if readable is not None:
        kept = [i for i, doc_id in enumerate(id_row) if readable(doc_id)][:n]
        id_row = [id_row[i] for i in kept]
        meta_row = [meta_row[i] if i < len(meta_row) else None for i in kept]
        distances = [distances[i] for i in kept]
    if (
        not type_narrowed
        and len(distances) >= 2
        and len({round(d, 6) for d in distances}) == 1
    ):
        raise DegradedIndexError(
            f"vector index returned {len(distances)} results at an identical "
            f"distance ({distances[0]}); this is a degraded/unavailable index, "
            "not a ranking. Rebuild it with `athenaeum reindex`."
        )

    hits: list[tuple[str, str, float]] = []
    for i, doc_id in enumerate(id_row):
        meta = meta_row[i] if i < len(meta_row) else None
        if not isinstance(meta, dict):
            meta = {}
        name = meta.get("name", doc_id.replace(".md", ""))
        hits.append((doc_id, name, distances[i]))
        if len(hits) >= n:
            break
    return hits


# athenaeum#3873: the first CPython the `vector` extra's `chromadb` dependency is
# NOT installed on (pyproject.toml marks it `python_version < "3.15"`): chromadb
# needs onnxruntime, which has no wheel for it yet.
_VECTOR_EXTRA_FIRST_UNSUPPORTED_PYTHON = (3, 15)


def _vector_unavailable_reason(version: tuple[int, int] | None = None) -> str:
    """Say why chromadb is missing and what to do, for the running Python.

    On a Python the ``vector`` extra does not cover, ``pip install
    athenaeum[vector]`` succeeds without chromadb (environment marker), so the
    only place an installer can be told why is here, when the backend is used.
    """
    major_minor = version or (sys.version_info[0], sys.version_info[1])
    if major_minor >= _VECTOR_EXTRA_FIRST_UNSUPPORTED_PYTHON:
        return (
            f"The vector extra is not available on Python "
            f"{major_minor[0]}.{major_minor[1]} yet (onnxruntime has no wheel for "
            "it); use Python 3.13/3.14 or set search_backend: fts5."
        )
    return "Install with: pip install athenaeum[vector]"


class VectorBackend:
    """Semantic search via chromadb with local embeddings.

    Requires ``pip install athenaeum[vector]`` (chromadb).
    Uses the default ``all-MiniLM-L6-v2`` embedding model unless an
    alternate model name is passed (issue athenaeum#315 config seam).
    """

    # Text length used both as the embedded document and as the batch cap.
    _DOC_LIMIT = 4000
    _BATCH_SIZE = 5000

    # Issue athenaeum#964 (AC amendment 1): the filterable-METADATA contract
    # version, stamped into the manifest at build time and compared before an
    # incremental build the same way ``FTS5Backend._SCHEMA_VERSION`` gates the
    # FTS5 table shape. Bump whenever a metadata key is added/removed/
    # reinterpreted. A mismatch (including a pre-athenaeum#964 manifest, which has
    # no key at all) forces a FULL rebuild — the athenaeum#370 stat pre-filter would
    # otherwise leave every untouched page's metadata on the old shape
    # forever. Version 2 == the ``type``-aware shape. Version 3 == the
    # ``hnsw:search_ef`` collection setting below (issue athenaeum#2023):
    # chromadb fixes that setting at ``create_collection`` time and the
    # live HNSW segment ignores a later ``modify`` until reopened, so an
    # index created under the old default can only pick the new width up
    # through a full rebuild -- exactly what a version mismatch forces.
    #
    # Version 4 (athenaeum#2990) adds the ``surface`` metadata key so one
    # surface's embeddings can be listed and removed on their own.
    _METADATA_SCHEMA_VERSION = 4
    # Issue athenaeum#2023: HNSW candidate-list width for every query
    # (chromadb's ``hnsw:search_ef``). chromadb's default (100) is an
    # APPROXIMATE search: measured on the 1000-page ``medium`` eval corpus
    # with the real ``all-MiniLM-L6-v2`` embedder, 5 of 5 fresh builds
    # dropped at least one true top-15 neighbour (13 of 225 probe cells),
    # including a rank-2 page at squared-L2 1.06 while rank 15 sat at
    # 1.34 -- and WHICH pages drop varies build to build because the
    # graph construction is not deterministic (same miss pattern with
    # ``hnsw:num_threads: 1``). The pages lost are characteristically a
    # near-duplicate of another page -- a stale page and its correction,
    # a distractor and its target -- which is the exact shape the recall
    # layer exists to surface. Widening the search to this many
    # candidates per query made every one of the same probes match an
    # exhaustive brute-force ranking exactly (0 of 5 builds, 0 of 225
    # cells, at both 1 000 and 10 000) with no measurable query-latency
    # change (0.8 ms vs 1.0 ms on 1000 pages): hnswlib stops expanding
    # once no closer candidate remains, so on a personal-sized collection
    # the width is a ceiling, not a cost. Collections larger than this
    # stay approximate above the ceiling -- deliberately bounded rather
    # than ``count`` so a very large corpus cannot turn every recall
    # into a full scan. Must be set at CREATE time (see the schema
    # version note above); chromadb honours the legacy ``hnsw:*``
    # metadata keys on every release in our supported range
    # (``>=0.5.0,<2.0``), mapping them onto its configuration object
    # from 1.x on.
    _HNSW_SEARCH_EF = 10_000

    def __init__(self, embedding_model: str | None = None) -> None:
        """Construct the backend.

        ``embedding_model`` (issue athenaeum#315 seam) selects the sentence-transformer
        model. ``None`` and the documented default ``all-MiniLM-L6-v2`` both
        use chromadb's built-in default embedding function unchanged — the
        default is NOT changed here. A non-default name is only honored if
        chromadb's sentence-transformer EF can load it; the manifest records
        the model so swapping it forces a one-time full re-embed (the eval
        opportunity noted at DEFAULT_EMBEDDING_MODEL).
        """
        self.embedding_model = embedding_model or DEFAULT_EMBEDDING_MODEL
        # Build-generation this process last opened a client for (issue athenaeum#489).
        # ``None`` forces a cache-clear on the first query so a process that
        # started before an out-of-process reindex never serves stale results.
        self._seen_generation: str | None = None
        # Issue athenaeum#1825: instance-level, not module/global -- a single
        # recall_search call that falls back to fts5 can invoke query() on
        # this SAME backend instance twice (the primary query, then the
        # widened hybrid-fusion re-query in recall_service._recall_via_backend),
        # and the AC is ONE warning per recall, not one per query() call.
        self._chromadb_missing_warned = False

    def incremental_reuse_blocker(
        self, cache_dir: Path, stored: dict[str, Any] | None
    ) -> str | None:
        """Why this on-disk index cannot be reused as-is, or ``None`` (athenaeum#1459).

        The vector half of the shared "is this index usable as-is?" answer —
        see :meth:`FTS5Backend.incremental_reuse_blocker` for why both the
        build and the staleness preview consult one implementation.

        The three blockers are the ones :meth:`build_index` has always applied:
        a missing collection dir (a ``stat``), an embedding-model swap (which
        must re-embed everything, or the corpus stays embedded under a model
        the queries no longer use), and a metadata-schema roll (athenaeum#964).
        All three are answered from the manifest dict and one ``is_dir`` —
        chromadb is never opened and no model is ever loaded, which is what
        keeps the athenaeum#1456 idle-tick gate cheap.
        """
        if stored is None:
            return "no manifest"
        vector_dir = cache_dir / _VECTOR_DIR
        if not _vector_dir_present(cache_dir):
            return f"collection dir missing at {vector_dir}"
        stored_model = stored.get("embedding_model")
        if stored_model != self.embedding_model:
            return (
                f"embedding model {stored_model!r}, expected {self.embedding_model!r}"
            )
        # Issue athenaeum#964 (AC amendment 1): a manifest predating the metadata
        # schema stamp (``None``) or stamped with an older contract version
        # must NOT be reused incrementally — same rule the model swap above
        # already applies.
        stored_metadata_schema = stored.get("metadata_schema_version")
        if stored_metadata_schema != self._METADATA_SCHEMA_VERSION:
            return (
                f"metadata schema version {stored_metadata_schema!r}, expected "
                f"{self._METADATA_SCHEMA_VERSION!r}"
            )
        # Issue athenaeum#3425: a manifest next to an empty/new index must never
        # lead to an incremental build that believes everything is indexed.
        if not local.probe(vector_dir / "chroma.sqlite3").is_file:
            return f"collection store missing under {vector_dir}"
        runaway = _runaway_segment_reason(vector_dir)
        if runaway is not None:
            return f"runaway HNSW segment ({runaway})"
        return None

    def _refresh_on_reindex(self, vector_dir: Path) -> None:
        """Clear chromadb's process-global cache if the index was rebuilt (athenaeum#489).

        chromadb caches ``PersistentClient`` *systems* per-path at the module
        level (``SharedSystemClient``). An out-of-process ``athenaeum reindex``
        replaces the on-disk collection but leaves THIS process's cached system
        pinned to the old (now-deleted) state — so a subsequent open serves
        silently-degraded results, then hard-crashes with ``'NoneType' object
        has no attribute 'get'``, until the process is restarted.

        Compare the on-disk build-generation token against what we last opened;
        on any change, drop the cached system so the next ``PersistentClient``
        re-reads the true on-disk state. This is the same reset ``build_index``
        performs in the *reindexing* process — done here for the *reading*
        (server) process, which never sees that reindex.
        """
        generation = _read_generation(vector_dir)
        if generation == self._seen_generation:
            return
        try:
            from chromadb.api.client import SharedSystemClient

            # Issue athenaeum#1816: hold the same lock build_index uses around
            # this clear -- it mutates the same process-global dict.
            with _VECTOR_CLIENT_LOCK:
                SharedSystemClient.clear_system_cache()
        except Exception:  # noqa: BLE001 — pragma: no cover - chromadb internals moved
            # If the internal moved, we simply don't get auto-reopen — the
            # pre-athenaeum#489 behaviour — never a crash from the fix itself.
            pass
        self._seen_generation = generation

    def _get_chromadb(self) -> Any:
        """Import and return the ``chromadb`` module, raising a friendly error if absent.

        Also disables onnxruntime's telemetry client (issue athenaeum#1899) —
        see :func:`athenaeum.embedding.disable_onnxruntime_telemetry` for why
        this is the correct place to do it and why it must run before returning: every other
        ``VectorBackend`` method that touches embeddings or queries goes
        through this method first to get its ``chromadb`` handle, so this is
        the one choke point guaranteed to run before onnxruntime's first
        inference on every backend-open path.
        """
        try:
            import chromadb

            disable_onnxruntime_telemetry()
            return chromadb
        except ImportError as exc:
            raise ImportError(
                "Vector backend requires chromadb. "
                + _vector_unavailable_reason()
            ) from exc

    def _embedding_function(self) -> Any | None:
        """Return the chromadb embedding function, or ``None`` for the default.

        The default model uses chromadb's built-in EF (``None``) so behavior
        is byte-for-byte unchanged. A non-default model constructs a
        SentenceTransformer EF; if that import/construction fails we fall
        back to the default rather than crashing the rebuild.
        """
        if self.embedding_model == DEFAULT_EMBEDDING_MODEL:
            return None
        try:
            from chromadb.utils import embedding_functions

            return embedding_functions.SentenceTransformerEmbeddingFunction(
                model_name=self.embedding_model
            )
        except Exception:  # noqa: BLE001 — pragma: no cover - optional-model fallback
            import logging

            logging.getLogger(__name__).warning(
                "embedding model %r unavailable; falling back to default %r",
                self.embedding_model,
                DEFAULT_EMBEDDING_MODEL,
            )
            return None

    def _add_records(
        self,
        collection: Any,
        records: list[tuple[str, Path, str, str, dict[str, Any], tuple[str, str]]],
        config: dict[str, Any] | None = None,
        intake: set[str] | None = None,
    ) -> None:
        """Embed and add a batch of scanned records to the collection. *intake* is as for
        :meth:`FTS5Backend._insert`."""
        ids: list[str] = []
        documents: list[str] = []
        metadatas: list[dict[str, str]] = []
        for indexed_name, path, _h, text, meta, _s in records:
            text = _indexed_text(text)  # before a field is read or cut
            name, _tags, _aliases, _description = _extract_frontmatter_fields(text)
            if not name:
                name = path.stem
            # Issue athenaeum#312: the effective audience is stored as the same
            # delimited string as FTS5 (push telemetry reads it back; no query
            # filters on it).
            ids.append(indexed_name)
            # Issue athenaeum#426 (stub hygiene): a pointer stub contributes NOTHING
            # beyond its one-line pointer body to embeddings — embedding the
            # full frontmatter+body (like every other page) would defeat the
            # point of converting a duplicate into a stub in the first place.
            # Fall back to the full ``text`` when the page has no frontmatter
            # (parse_frontmatter returned an empty dict) so a non-wiki-shaped
            # file is unaffected.
            if meta and is_pointer_stub(meta):
                _fm, doc_body = parse_frontmatter(text)
                doc_text = doc_body.strip()
            elif meta:
                # Issue athenaeum#1603: for a page whose frontmatter alone
                # exceeds ~850 chars (routine for an auto-memory page with a
                # ``sources:`` provenance block), the embedded vector was
                # BYTE-IDENTICAL whether ``_add_records`` fed the model the
                # frontmatter alone, the ``_DOC_LIMIT`` (4000-char) slice, or
                # the whole file — measured at cosine distance 1.5167 for all
                # three against the page's own title as query. That is
                # because ``all-MiniLM-L6-v2``'s own max sequence length
                # (~256 tokens ≈ that same ~850 chars) truncates far below
                # ``_DOC_LIMIT``, and the tokens that make it into that
                # window are frontmatter first (``name:``, ``cluster_id:``,
                # ``sources:`` session UUIDs, quoted ``claim:`` text) — so
                # the body never reaches the model at all. The page's own
                # title (the first line) DOES reach the model, but diluted
                # into a single line among ~250 tokens of YAML/UUID noise
                # semantically unrelated to any topical query.
                # ``_DOC_LIMIT`` is therefore dead code with respect to what
                # actually gets embedded for these pages — verified by
                # embedding query/document text through the same code path
                # for identical input (byte-identical vectors, distance
                # 0.0), which rules out a query/document embedding-path or
                # model mismatch (H1) and a raw-vs-normalized distance
                # mismatch (H4): the returned vectors are already unit-norm.
                # Fix: strip the frontmatter and lead with the title, so the
                # ~850 chars that actually reach the model are exactly the
                # ones a title/topic query can match against. A page whose
                # frontmatter fails to parse (``meta`` falsy) keeps the
                # pre-athenaeum#1603 full-``text`` behavior below —
                # deliberately conservative: don't guess at a title this
                # code couldn't extract.
                _fm, doc_body = parse_frontmatter(text)
                doc_body = doc_body.strip()
                doc_text = f"{name}\n\n{doc_body}" if doc_body else name
            else:
                doc_text = text
            uncompiled = _under_prefixes(indexed_name, intake or set())
            shown = _uncompiled_text(doc_text, config) if uncompiled else searched_text(doc_text)
            documents.append(shown[: self._DOC_LIMIT])
            metadatas.append(
                {
                    "name": name,
                    "filename": indexed_name,
                    "audience": audience_index_string(meta),
                    # Issue athenaeum#964: same precedence resolver the FTS5 ``type``
                    # column uses (top-level ``type:`` wins, ``metadata.type``
                    # falls back), so a page found by one backend's filter is
                    # found by the other's too.
                    "type": resolve_page_type(meta),
                    # athenaeum#2990: the surface this embedding came from.
                    "surface": surface_of(indexed_name),
                }
            )
        for i in range(0, len(ids), self._BATCH_SIZE):
            end = min(i + self._BATCH_SIZE, len(ids))
            collection.add(
                ids=ids[i:end],
                documents=documents[i:end],
                metadatas=metadatas[i:end],
            )

    def _open_collection(self, cache_dir: Path) -> Any | None:
        """Open the existing collection, or ``None`` when there is none to open."""
        if not _vector_dir_present(cache_dir):
            return None
        chromadb = self._get_chromadb()
        from chromadb.api.client import SharedSystemClient

        with _VECTOR_CLIENT_LOCK:
            SharedSystemClient.clear_system_cache()
            try:
                client = _open_client(chromadb, cache_dir)
                return client.get_collection(
                    _VECTOR_COLLECTION, embedding_function=self._embedding_function()
                )
            except Exception:  # noqa: BLE001 - no usable collection: nothing derived
                return None

    def list_surface(self, cache_dir: Path, surface: str) -> list[str]:
        """Ids of every embedding derived from *surface*, sorted (athenaeum#2990)."""
        collection = self._open_collection(cache_dir)
        if collection is None:
            return []
        got = collection.get(where={"surface": surface}, include=[])
        return sorted(str(i) for i in got["ids"])

    @staticmethod
    def _sweep_stale_vector_dirs(cache_dir: Path) -> None:
        """Remove temp/aside dirs a crashed rebuild left behind (athenaeum#3425).

        Safe only under the write lock, which every caller holds.
        """
        local.handoff(_VECTOR_KIND, cache_dir=cache_dir).sweep_stale(0)

    def remove_surface(self, cache_dir: Path, surface: str) -> int:
        """Delete every embedding derived from *surface*; return the count.

        athenaeum#2990. A metadata-filtered delete: other surfaces' vectors
        are untouched. The manifest drops this surface's entries (see
        :meth:`FTS5Backend.remove_surface`).
        """
        with _vector_write_lock(cache_dir):
            return self._remove_surface_locked(cache_dir, surface)

    def _remove_surface_locked(self, cache_dir: Path, surface: str) -> int:
        removed = 0
        collection = self._open_collection(cache_dir)
        if collection is None and _vector_dir_present(cache_dir):
            # Pruning the manifest now would leave embeddings that nothing
            # tracks; fail loudly and leave the manifest as it was.
            raise RuntimeError(
                f"vector index at {cache_dir / _VECTOR_DIR} could not be opened; "
                f"embeddings for surface {surface!r} were not removed"
            )
        if collection is not None:
            ids = collection.get(where={"surface": surface}, include=[])["ids"]
            if ids:
                collection.delete(ids=ids)
            removed = len(ids)
            _write_generation(cache_dir / _VECTOR_DIR)
        _prune_manifest_surface(cache_dir / _VECTOR_MANIFEST, surface)
        return removed

    def build_index(
        self,
        store: storage.StorageFacade,
        cache_dir: Path,
        *,
        location: str | None = None,
        indexed_roots: Iterable[IndexedRoot] | None = None,
        incremental: bool = True,
        include_globs: Iterable[str] | None = None,
        exclude_globs: Iterable[str] | None = None,
        as_of: date | None = None,
        full_rehash_max_age_days: float = _DEFAULT_FULL_REHASH_MAX_AGE_DAYS,
        config: dict[str, Any] | None = None,
        only_files: Sequence[Path] | None = None,
        lock_wait: float | None = None,
        only_update: bool = False,
    ) -> int:
        """Build a chromadb collection from wiki + extra intake roots.

        See :meth:`SearchBackend.build_index` for the full contract.
        Incremental by default (issue athenaeum#348): only added/changed/removed
        pages are (re-)embedded, keyed off a whole-file content-hash
        manifest sidecar. A no-op rebuild re-embeds nothing. An as-of build
        (``as_of`` set, issue athenaeum#308) is always a full build reflecting that
        date's validity windows. ``full_rehash_max_age_days`` (issue athenaeum#373)
        periodically forces a full re-hash on the incremental path — the change
        delta is still applied incrementally (no full re-embed).

        Issue athenaeum#3425: the whole build -- manifest read, scan, delta and
        write -- runs under a cross-process exclusive ``flock`` so concurrent
        writers (several ``serve`` processes, ``ingest``, the recall hook)
        serialise instead of corrupting the shared HNSW segment. *lock_wait* is how
        many seconds to wait for it before :class:`IndexBusy`; ``None`` waits.

        With *only_update* the build never embeds the whole corpus: where it would
        rebuild in full, or embed more than :data:`ONLY_UPDATE_PAGES`, it raises
        :class:`FullRebuildNeeded` and changes nothing.
        """
        if _kept_index(store, location, config, local.probe(cache_dir / _VECTOR_MANIFEST).exists):
            return 0
        _require_caller_for_intake(indexed_roots)
        try:
            self._get_chromadb()
            with _vector_write_lock(cache_dir, lock_wait):
                total = self._build_index_locked(
                    store,
                    cache_dir,
                    location=location,
                    indexed_roots=indexed_roots,
                    incremental=incremental,
                    include_globs=include_globs,
                    exclude_globs=exclude_globs,
                    as_of=as_of,
                    full_rehash_max_age_days=full_rehash_max_age_days,
                    config=config,
                    only_files=only_files,
                    only_update=only_update,
                )
                _save_raw_labels(config, indexed_roots, cache_dir, only_files)
                return total
        except (IndexBusy, FullRebuildNeeded):
            raise  # not a failure of the index: nothing in it was touched
        except Exception as exc:
            _record_vector_failure(cache_dir, "vector_refresh_failed", exc)
            raise

    def _build_index_locked(
        self,
        store: storage.StorageFacade,
        cache_dir: Path,
        *,
        location: str | None = None,
        indexed_roots: Iterable[IndexedRoot] | None,
        incremental: bool,
        include_globs: Iterable[str] | None,
        exclude_globs: Iterable[str] | None,
        as_of: date | None,
        full_rehash_max_age_days: float,
        config: dict[str, Any] | None,
        only_files: Sequence[Path] | None = None,
        only_update: bool = False,
    ) -> int:
        wiki_res = _wiki_at(store, location)
        chromadb = self._get_chromadb()
        vector_dir = cache_dir / _VECTOR_DIR
        manifest_path = cache_dir / _VECTOR_MANIFEST

        # Issue athenaeum#308: an as-of view is a historical snapshot — never diff it
        # against (or seed) the live manifest, so force a full build.
        stored = (
            _load_manifest(manifest_path) if incremental and as_of is None else None
        )
        # Incremental only when we have a prior manifest, a live collection
        # dir, the SAME embedding model (a model swap must re-embed all), AND
        # the SAME metadata schema version — all of which
        # ``incremental_reuse_blocker`` answers, so the athenaeum#1456 staleness
        # preview can apply the identical checks instead of its own copy
        # (issue athenaeum#1459). Only the caller policy (``incremental``,
        # ``as_of``) is decided here.
        source = _wiki_source(wiki_res)
        do_incremental = (
            incremental
            and as_of is None
            and self.incremental_reuse_blocker(cache_dir, stored) is None
            and vector_source(cache_dir) == source  # athenaeum#4389, as FTS5
        )
        if only_update and not do_incremental:
            raise FullRebuildNeeded(
                self.incremental_reuse_blocker(cache_dir, stored)
                or "the index was built from another wiki folder"
            )
        if incremental and as_of is None and stored is not None:
            runaway = _runaway_segment_reason(vector_dir)
            if runaway is not None:
                import logging

                logging.getLogger(__name__).warning(
                    "vector index segment looks runaway (%s); "
                    "doing a FULL rebuild instead of an incremental one",
                    runaway,
                )

        # Issue athenaeum#373: self-healing full-re-hash backstop (identical to FTS5).
        # On the incremental path, force a full re-hash of every file when the
        # manifest has not recorded one within the max age — the change delta is
        # still applied incrementally (no rmtree / full re-embed).
        #
        # Issue athenaeum#977: also stale when the manifest predates the opaque-token
        # schema — see the identical comment in ``FTS5Backend.build_index``.
        now = _now()
        last_rehash = _manifest_last_full_rehash(stored)
        stale = _full_rehash_due(stored, full_rehash_max_age_days, now=now)

        # Issue athenaeum#370: stat pre-filter the scan on the incremental path only —
        # a full (re)build embeds every scanned record and cannot use the
        # placeholder text/meta that stat-matched rows carry. A stale incremental
        # build (athenaeum#373) also passes ``prior=None`` to force a re-hash of all.
        policy = _policy_for_build(wiki_res.store, wiki_res.location, indexed_roots)
        prior = None
        if do_incremental and only_files is not None:
            prior = _named_prior(stored)
        elif do_incremental and not stale:
            prior = _scan_prior(stored, _load_manifest(cache_dir / _FTS5_MANIFEST))
        partial = only_files is not None and bool(prior)
        if not partial:
            prior = _prior_under_policy(prior, stored, policy, indexed_roots)
            if _exclusions_changed(stored, config):
                prior = None

        def _scan(with_prior: dict[str, tuple[str, str, str]] | None) -> tuple[
            list[tuple[str, Path, str, str, dict[str, Any], tuple[str, str]]],
            dict[str, str],
            dict[str, tuple[str, str]],
        ]:
            recs = list(
                _scan_indexed_records(
                    wiki_res.store,
                    indexed_roots,
                    wiki_location=wiki_res.location,
                    include_globs=include_globs,
                    exclude_globs=exclude_globs,
                    as_of=as_of,
                    prior=with_prior,
                    config=config,
                    only_files=only_files,
                    policy=policy,
                )
            )
            return (
                recs,
                {name: h for name, _p, h, _t, _m, _s in recs},
                {name: s for name, _p, _h, _t, _m, s in recs},
            )

        current, current_hashes, current_stats = _scan(prior)

        # chromadb caches PersistentClient systems per-path at the module
        # level. Clear it so a fresh client sees the true on-disk state
        # (avoids stale-collection "already exists" desync — see issue athenaeum#32).
        #
        # Issue athenaeum#1816: this clear plus the client/collection acquisition
        # below must run under `_VECTOR_CLIENT_LOCK` -- `clear_system_cache()`
        # replaces chromadb's ENTIRE process-global system cache, keyed by
        # persist directory, so an unguarded concurrent call from another
        # worker's build_index() evicts THIS worker's own in-flight system
        # registration and a later access raises KeyError on this worker's
        # own vector_dir path. See the lock's own docstring for the full
        # mechanism. Never held through `_add_records` (the embedding/insert
        # work) -- only the acquire step touches the shared dict.
        from chromadb.api.client import SharedSystemClient

        if do_incremental:
            with _VECTOR_CLIENT_LOCK:
                SharedSystemClient.clear_system_cache()
                try:
                    client = _open_client(chromadb, cache_dir)
                    collection = client.get_collection(
                        _VECTOR_COLLECTION,
                        embedding_function=self._embedding_function(),
                    )
                except Exception as exc:
                    if only_update:
                        raise FullRebuildNeeded(
                            f"the collection could not be opened ({type(exc).__name__})"
                        ) from exc
                    # Corrupt / missing collection despite a manifest — fall back
                    # to a clean full rebuild rather than accreting a bad delta.
                    # Issue athenaeum#370: log it — a silent full rmtree+re-embed of a 21k
                    # corpus was indistinguishable from a hang. WARNING so a real
                    # (expensive) full rebuild is diagnosable, not silent.
                    import logging

                    logging.getLogger(__name__).warning(
                        "vector incremental open failed (%s: %s); "
                        "falling back to FULL rebuild (rmtree + re-embed all)",
                        type(exc).__name__,
                        exc,
                    )
                    do_incremental = False

        if not do_incremental:
            # A stat pre-filtered scan yields placeholder bodies for unchanged
            # rows; a full rebuild embeds every row, so re-scan with full reads
            # first (only when we took the fast-path).
            if prior is not None:
                current, current_hashes, current_stats = _scan(None)
            # Full (re)build. Issue athenaeum#3425: build into a sibling temp
            # dir and swap it into place, so a reader never sees a half-built
            # collection (the old in-place rmtree + rebuild exposed one for the
            # whole embed). A full wipe-and-recreate is still the robust reset
            # for chromadb's SQLite/rust-store desync (issue athenaeum#32).
            self._sweep_stale_vector_dirs(cache_dir)
            with local.handoff(_VECTOR_KIND, cache_dir=cache_dir).rebuild() as scratch:
                # Issue athenaeum#1816: same race as the incremental branch above --
                # this clear + acquire must be serialized against every other
                # worker's concurrent build_index()/query() calls.
                with _VECTOR_CLIENT_LOCK:
                    SharedSystemClient.clear_system_cache()
                    client = scratch.call(chromadb.PersistentClient, path=local.HANDOFF_PATH)
                    collection = client.create_collection(
                        _VECTOR_COLLECTION,
                        embedding_function=self._embedding_function(),
                        # Issue athenaeum#2023: exact (not approximate) nearest-
                        # neighbour search for personal-sized collections -- see
                        # ``_HNSW_SEARCH_EF``. Create-time only: chromadb ignores
                        # a post-hoc ``modify`` on the already-open segment.
                        metadata={"hnsw:search_ef": self._HNSW_SEARCH_EF},
                    )
                self._add_records(collection, current, config, _intake_prefixes(indexed_roots))
                # Release this process's handle on the temp dir before the swap.
                del collection, client
                with _VECTOR_CLIENT_LOCK:
                    SharedSystemClient.clear_system_cache()
                # Drop the manifest first: a crash between the swap and the manifest
                # write must leave "no manifest" (=> full rebuild), never a stale
                # manifest beside a new index.
                # A manifest that cannot be removed cannot be rewritten
                # either; `_publish_manifest` reports that below.
                with contextlib.suppress(OSError):
                    _manifest_state(manifest_path).delete()
            # Leaving the block swapped the new directory into place. The
            # generation token is stamped right after it (athenaeum#489:
            # long-lived readers reopen on change); a reader that looks between the
            # swap and the stamp sees no token, which differs from the one it last
            # opened, so it clears its stale handle then as well.
            _write_generation(vector_dir)
            _publish_manifest(
                cache_dir,
                None if as_of else now,
                current_hashes,
                {
                    "embedding_model": self.embedding_model,
                    "metadata_schema_version": self._METADATA_SCHEMA_VERSION,
                    _AS_SHOWN_KEY: True,
                    _SOURCE_KEY: source,
                    # A full build read every file, named files or not.
                    **_policy_record(policy, stored, partial=False),
                    **_exclusions_record(config, stored, partial=False),
                },
                stats=current_stats,
                last_full_rehash_at=now,
            )
            return len(current)

        # Incremental path — diff and apply only the delta.
        stored_hashes = _manifest_hashes(stored)
        added, changed, removed = _compute_delta(current_hashes, stored_hashes)

        # Delete, then let ``add`` embed: any other write order (an upsert, or
        # embedding first and adding straight after the delete) costs true
        # neighbours in the HNSW graph. The safety is in the manifest instead:
        # it says these ids are not indexed before anything is touched, so a
        # failure or a kill from here on leaves exactly them to redo.
        reindex = set(added) | set(changed)
        if only_update and len(reindex) > ONLY_UPDATE_PAGES:
            raise FullRebuildNeeded(f"{len(reindex)} pages wait to be embedded")
        _mark_unindexed(manifest_path, [*removed, *changed, *added])
        to_delete = removed + changed
        if added:
            # A build that could not mark or record its work leaves ids behind,
            # and ``add`` ignores an existing id.
            to_delete += collection.get(ids=added, include=[])["ids"]
        if to_delete:
            collection.delete(ids=to_delete)
        if reindex:
            self._add_records(
                collection,
                [rec for rec in current if rec[0] in reindex],
                config,
                _intake_prefixes(indexed_roots),
            )
        total = int(collection.count())
        # Named files alone say nothing about the other pages: the time of the last
        # build that listed them stands, and so does what it failed to do.
        _publish_manifest(
            cache_dir,
            vector_built_at(cache_dir) if partial else now,
            current_hashes,
            {
                "embedding_model": self.embedding_model,
                "metadata_schema_version": self._METADATA_SCHEMA_VERSION,
                # Named files alone say nothing about how the others are embedded.
                _AS_SHOWN_KEY: not partial or bool((stored or {}).get(_AS_SHOWN_KEY)),
                _SOURCE_KEY: source,
                **_policy_record(policy, stored, partial=partial),
                **_exclusions_record(config, stored, partial=partial),
            },
            stats=current_stats,
            last_full_rehash_at=(now if stale and not partial else last_rehash),
            partial=partial,
        )
        _write_generation(vector_dir)  # athenaeum#489: mark this rebuild for readers
        return total

    def query(
        self,
        query: str,
        cache_dir: Path,
        *,
        n: int = 5,
        exclude: set[str] | None = None,
        wiki_store: storage.StorageFacade | None = None,
        wiki_location: str | None = None,
        as_of: date | None = None,
        type_filter: str | Sequence[str] | None = None,
        metadata_only: bool = False,
        readable: Callable[[str], bool] | None = None,
        as_shown: bool = False,
    ) -> list[tuple[str, str, float]]:
        """Query the chromadb collection with semantic search.

        Issue athenaeum#1825: ``vector`` is now the shipped default backend,
        so a default install that never ran ``pip install athenaeum[vector]``
        must still answer a recall -- chromadb missing can no longer surface
        as an uncaught ``ImportError`` here. ``_get_chromadb()`` is called
        FIRST, before the ``vector_dir`` existence check below, precisely so
        this catches the common case (chromadb absent, no vector index ever
        built) the same way as the rarer one (chromadb absent, a vector
        index exists from a previous install). One warning, then delegate to
        :class:`FTS5Backend` against the SAME ``cache_dir`` -- the FTS5 index
        is built unconditionally by ``session-start-recall.sh`` regardless of
        ``search_backend``, so it is present in every real deployment this
        degrades into. ``build_index``/other methods are unaffected: building
        a vector index genuinely requires chromadb, and its own
        ``ImportError`` (via ``_get_chromadb()``) stays an explicit,
        actionable failure -- this fallback is scoped to answering a query.
        """
        del as_of  # athenaeum#308: vector filters at build time; as-of view = as-of index
        try:
            chromadb = self._get_chromadb()
        except ImportError as exc:
            _record_vector_failure(cache_dir, "vector_query_failed", exc)
            if not self._chromadb_missing_warned:
                self._chromadb_missing_warned = True
                import logging

                logging.getLogger(__name__).warning(
                    "search: search_backend=\"vector\" is configured but chromadb "
                    "is not installed -- %s "
                    "Falling back to the fts5 backend for this query.",
                    _vector_unavailable_reason(),
                )
            return FTS5Backend().query(
                query,
                cache_dir,
                n=n,
                exclude=exclude,
                wiki_store=wiki_store,
                wiki_location=wiki_location,
                type_filter=type_filter,
                metadata_only=metadata_only,
                readable=readable,
                as_shown=as_shown,
            )
        if as_shown and _vector_dir_present(cache_dir):
            if not (_load_manifest(cache_dir / _VECTOR_MANIFEST) or {}).get(_AS_SHOWN_KEY):
                raise DegradedIndexError("the vector index is from an earlier version")
        del wiki_store, wiki_location  # Vector reads the pre-built chromadb collection
        del metadata_only  # athenaeum#1789: FTS5-only knob, no-op here (Protocol-shared param)

        vector_dir = cache_dir / _VECTOR_DIR
        if not _vector_dir_present(cache_dir):
            return []

        try:
            # athenaeum#489: re-open if an out-of-process reindex replaced the collection.
            self._refresh_on_reindex(vector_dir)

            # Issue athenaeum#1816: same clear-cache/acquire race as build_index --
            # serialize against concurrent workers.
            got_collection = True
            with _VECTOR_CLIENT_LOCK:
                client = _open_client(chromadb, cache_dir)
                try:
                    collection = client.get_collection(_VECTOR_COLLECTION)
                except Exception as exc:  # noqa: BLE001 — chromadb's exception class moves across releases; can't import it directly
                    # chromadb raises an InvalidCollectionException (and occasionally
                    # bare ValueError from the rust binding) when the collection is
                    # absent or its metadata is corrupt. We can't import the exception
                    # class directly because chromadb reorganises it between releases,
                    # so we catch broadly but log the class name so a real bug
                    # doesn't sit silent — "vector returns nothing" was the top
                    # first-adopter confusion in the v0.2.0 review.
                    import logging

                    logging.getLogger(__name__).warning(
                        "vector get_collection(%s) failed with %s: %s; " "returning empty hits",
                        _VECTOR_COLLECTION,
                        type(exc).__name__,
                        exc,
                    )
                    _record_vector_failure(cache_dir, "vector_query_failed", exc)
                    got_collection = False
            if not got_collection:
                return []

            count = collection.count()
            if count == 0:
                return []

            # Build where filter for exclusions
            exclude_clause: dict[str, Any] | None = None
            if exclude and len(exclude) == 1:
                exclude_clause = {"filename": {"$ne": next(iter(exclude))}}
            elif exclude and len(exclude) > 1:
                exclude_clause = {"filename": {"$nin": list(exclude)}}

            # Issue athenaeum#964: push the type predicate INSIDE the ``where`` —
            # ``type`` IS a single scalar metadata key, so it composes directly as
            # a native ``where`` clause, no Python post-filter needed.
            normalized_types = normalize_type_filter(type_filter)
            type_clause: dict[str, Any] | None = None
            if normalized_types is not None:
                type_clause = (
                    {"type": normalized_types[0]}
                    if len(normalized_types) == 1
                    else {"type": {"$in": list(normalized_types)}}
                )

            # Compose exclude + type WITH ``$and`` rather than one overwriting the
            # other (issue athenaeum#964) — a call passing both must honor both.
            clauses = [c for c in (exclude_clause, type_clause) if c is not None]
            where: dict[str, Any] | None
            if not clauses:
                where = None
            elif len(clauses) == 1:
                where = clauses[0]
            else:
                where = {"$and": clauses}

            fetch_n = min(n, count)

            results = collection.query(
                query_texts=[query],
                n_results=fetch_n,
                where=where,
            )
            while readable is not None and fetch_n < count:
                found = (results.get("ids") or [[]])[0]
                if len(found) < fetch_n or sum(map(readable, found)) >= n:
                    break
                fetch_n = min(fetch_n * 4, count)
                results = collection.query(
                    query_texts=[query],
                    n_results=fetch_n,
                    where=where,
                )

            # athenaeum#489 AC3/AC4: guard None metadata (no 'NoneType'.get crash) and
            # surface a degenerate flat-score result set as an explicit error —
            # unless a type filter (athenaeum#964) legitimately narrowed the candidate
            # set, in which case a coincidental distance tie is not a signal.
            return _hits_from_query_results(
                results, n, type_narrowed=normalized_types is not None, readable=readable
            )
        except Exception as exc:
            # The per-prompt hook swallows this and serves keyword results.
            _record_vector_failure(cache_dir, "vector_query_failed", exc)
            raise

    def fetch_embeddings(
        self,
        ids: Iterable[str],
        cache_dir: Path,
    ) -> dict[str, list[float]]:
        """Return ``{id: embedding_vector}`` for the given indexed filenames.

        Narrow accessor for clustering (issue athenaeum#196). Reuses the collection
        built by :meth:`build_index` — does NOT invoke a second embedding
        provider. Missing ids are silently omitted so callers can cluster
        over the intersection of "requested" and "actually indexed".
        Returns ``{}`` when the collection does not exist or is empty.

        Issue athenaeum#370: this is a pure READ of stored embeddings (``get`` with
        ``include=["embeddings"]`` never embeds), so the collection is opened
        with ``embedding_function=None`` — the default arg is a module-level
        ``DefaultEmbeddingFunction()`` that (in a future chromadb) could pull in
        the ONNX model on this read-only path. Passing ``None`` guarantees the
        embedding backend is never constructed here.
        """
        chromadb = self._get_chromadb()
        if not _vector_dir_present(cache_dir):
            return {}

        id_list = list(ids)
        if not id_list:
            return {}

        # athenaeum#489: re-open if an out-of-process reindex replaced the collection.
        self._refresh_on_reindex(cache_dir / _VECTOR_DIR)

        client = _open_client(chromadb, cache_dir)
        try:
            collection = client.get_collection(
                _VECTOR_COLLECTION, embedding_function=None
            )
        except Exception:  # noqa: BLE001 — missing/corrupt collection: degrade to no embeddings
            return {}

        try:
            result = collection.get(ids=id_list, include=["embeddings"])
        except Exception:  # noqa: BLE001 — chromadb read failure: degrade to no embeddings
            return {}

        out: dict[str, list[float]] = {}
        # chromadb returns embeddings as a numpy array — ``x or []`` raises
        # "truth value ambiguous" on it, so normalize with an explicit None
        # check instead of truthiness (issue athenaeum#370: this read path must work).
        result_ids = result.get("ids")
        if result_ids is None:
            result_ids = []
        embeddings = result.get("embeddings")
        if embeddings is None:
            embeddings = []
        for i, doc_id in enumerate(result_ids):
            if i >= len(embeddings):
                continue
            vec = embeddings[i]
            if vec is None:
                continue
            # chromadb returns numpy arrays in some versions — coerce to list
            out[doc_id] = [float(x) for x in vec]
        return out

    def purge_ids(
        self,
        ids: Iterable[str],
        cache_dir: Path,
    ) -> int:
        """Delete the given indexed filenames from the collection (issue athenaeum#425).

        Embedding hygiene for a fold-into-existing merge: when the resolver
        deletes old-slug wiki files after folding them into a canonical page,
        their stale vectors must not linger and surface as near-duplicate
        recall hits. Mirrors :meth:`fetch_embeddings`'s open pattern (a pure
        mutation of the existing collection — never constructs an embedding
        function, since a delete needs no embedding). Returns the number of
        ids requested that were plausibly present (best-effort — chromadb's
        ``delete`` does not report which ids actually existed); returns 0
        when the collection/vector dir does not exist, chromadb is not
        installed, or the input is empty. Never raises — a purge failure
        must not block the merge's file-level side effects, which have
        already happened by the time this runs.
        """
        try:
            chromadb = self._get_chromadb()
        except ImportError:
            return 0
        if not _vector_dir_present(cache_dir):
            return 0

        id_list = list(ids)
        if not id_list:
            return 0

        try:
            with _vector_write_lock(cache_dir):
                client = _open_client(chromadb, cache_dir)
                collection = client.get_collection(
                    _VECTOR_COLLECTION, embedding_function=None
                )
                collection.delete(ids=id_list)
        except Exception:  # noqa: BLE001 — purge must never break the merge (see docstring)
            return 0
        return len(id_list)


# ---------------------------------------------------------------------------
# Keyword backend (in-memory, scan-on-query)
# ---------------------------------------------------------------------------


def tokenize_keyword_query(query: str) -> list[str]:
    """Split a query into lowercase tokens of length >=2."""
    return [t for t in re.split(r"\W+", query.lower()) if len(t) >= 2]


def score_keyword_page(tokens: list[str], frontmatter: dict, body: str) -> float:
    """Score a wiki page against keyword tokens.

    Frontmatter fields (``name``, ``aliases``, ``tags``, ``description``,
    ``title``) match at 3x the weight of body hits.
    """
    if not tokens:
        return 0.0

    fm_parts: list[str] = []
    for key in ("name", "aliases", "tags", "description", "title"):
        val = frontmatter.get(key, "")
        if isinstance(val, list):
            fm_parts.append(" ".join(str(v) for v in val))
        else:
            fm_parts.append(str(val))
    fm_text = " ".join(fm_parts).lower()
    body_lower = body.lower()

    score = 0.0
    for token in tokens:
        score += fm_text.count(token) * 3.0
        score += body_lower.count(token) * 1.0
    return score


class KeywordScanNotSupportedError(RuntimeError):
    """Raised when :class:`KeywordBackend` is queried against a surface that
    does not declare ``cheap_local_scan`` (design note §7 honest-refusal
    rule; issue athenaeum#981, slice S6 of the whole-store adapter design
    lock, athenaeum#911).

    ``KeywordBackend.query`` re-globs and re-reads every page on **every**
    query (design note §3.1 walk W2) — cheap only because a local ``stat`` +
    ``read`` is effectively free. Unlike an index *build* (where
    incrementality amortises the cost, §3.3), the scan-on-query walk IS the
    query, so no amount of incrementality helps on a surface where each
    operation carries real latency: it would become an unbounded
    full-corpus round-trip on every single call. Per R4 ("no silent
    degradation"), the honest response is to refuse and name what is
    missing rather than pay that cost quietly.
    """


class KeywordBackend:
    """Scan-on-query keyword scoring over wiki frontmatter + body.

    No pre-built index: every query rereads the wiki. Frontmatter hits
    are weighted 3x body hits. Intended as a zero-setup fallback for
    small wikis or tests — FTS5 is the recommended default for real use.
    """

    def incremental_reuse_blocker(
        self, cache_dir: Path, stored: dict[str, Any] | None
    ) -> str | None:
        """Always ``None``: there is no persisted index to invalidate (athenaeum#1459).

        Protocol parity with the two indexed backends. This backend rescans on
        every query, so no on-disk artifact can go stale and nothing here can
        force a rebuild — the same reason :meth:`build_index` is a no-op.
        """
        del cache_dir, stored
        return None

    def build_index(
        self,
        store: storage.StorageFacade,
        cache_dir: Path,
        *,
        location: str | None = None,
        indexed_roots: Iterable[IndexedRoot] | None = None,
        incremental: bool = True,
        include_globs: Iterable[str] | None = None,
        exclude_globs: Iterable[str] | None = None,
        as_of: date | None = None,
        full_rehash_max_age_days: float = _DEFAULT_FULL_REHASH_MAX_AGE_DAYS,
        config: dict[str, Any] | None = None,
        only_files: Sequence[Path] | None = None,
    ) -> int:
        """No-op: the keyword backend rescans on every query.

        Returns a count that includes wiki entries + extra-root entries
        (``MEMORY.md`` and non-``.md`` files excluded) so status checks
        see a comparable number to the indexed backends. The ``incremental``
        / glob knobs (issue athenaeum#348), ``as_of`` (issue athenaeum#308), and
        ``full_rehash_max_age_days`` (issue athenaeum#373) are accepted for Protocol
        parity but inert here — there is no persisted manifest to diff, scope,
        or re-hash, and the temporal filter is applied at QUERY time
        (:meth:`query`), not here.
        """
        wiki_res = _wiki_at(store, location)
        wiki_dir = wiki_res.store.directory("wiki", location=wiki_res.location)
        del cache_dir, incremental, include_globs, exclude_globs, as_of
        del full_rehash_max_age_days
        # Issue athenaeum#532: the storage-adapter ``embedded`` policy is a persisted-index
        # concept; the keyword backend has no persisted index, so it is inert
        # here. Recall-time enforcement of the ``recallable`` policy applies to
        # keyword results the same as every backend, at the recall render layer
        # (``recall_service._recall_via_backend``).
        del config
        # Issue athenaeum#898: directory-segment-aware exclusion (not just
        # p.name) — see _wiki_relpath_excluded's docstring for why a
        # filename-only check missed wiki/_quarantine/... entirely.
        try:
            wiki_view = dir_view(wiki_dir)
        except (OSError, local.LocalRefusal):
            wiki_view = None
        count = sum(
            1
            for rel_path in _md_relpaths(wiki_view)
            if not _wiki_relpath_excluded(rel_path) and rel_path.name not in _INTAKE_SKIP_NAMES
        )
        if indexed_roots:
            for item in indexed_roots:
                spec = as_indexed_surface(item)
                root = spec.root
                if not local.probe(root).is_dir:
                    continue
                intake = bool(getattr(spec, "intake", False))
                try:
                    root_view = dir_view(root)
                except (OSError, local.LocalRefusal):
                    root_view = None
                count += sum(
                    1
                    for rel_path in _md_relpaths(root_view)
                    if rel_path.name not in _INTAKE_SKIP_NAMES
                    and (intake or not underscore_segment_excluded(rel_path.parent.parts))
                )
        return count

    def query(
        self,
        query: str,
        cache_dir: Path,
        *,
        n: int = 5,
        exclude: set[str] | None = None,
        wiki_store: storage.StorageFacade | None = None,
        wiki_location: str | None = None,
        as_of: date | None = None,
        type_filter: str | Sequence[str] | None = None,
        store: Store | None = None,
        metadata_only: bool = False,
        readable: Callable[[str], bool] | None = None,
        as_shown: bool = False,
        shown_as: Callable[[Any], Any] | None = None,
    ) -> list[tuple[str, str, float]]:
        """Score every non-underscore wiki page and return the top-n hits.

        ``as_of`` (issue athenaeum#308 slice 3) filters each page against its validity
        window at query time — the keyword backend scans on query, so it honors
        an as-of *rewind* directly (no as-of index build needed). ``None`` =
        today.

        ``store`` (issue athenaeum#981, design note §7 honest-refusal rule): the
        capability gate for this backend's scan-on-query walk (§3.1 W2), which
        re-globs and re-reads every page on every call — cheap only on a
        surface with ``cheap_local_scan``. Injectable so a test can supply a
        fake declaring ``capabilities.cheap_local_scan=False`` without a real
        non-filesystem adapter. Defaults to a
        :class:`~athenaeum.storage.filestore.FilesystemStore` over the wiki directory, which
        always declares ``cheap_local_scan=True`` — so the zero-setup
        filesystem fallback this backend exists for is unaffected.

        ``shown_as`` (issue athenaeum#4510) is what a page's texts are to the caller.
        A word is counted inside others here, so a page is scored as it is shown.
        """
        wiki_dir = None
        if wiki_store is not None:
            wiki_res = _wiki_at(wiki_store, wiki_location)
            wiki_dir = wiki_res.store.directory("wiki", location=wiki_res.location)
        del as_shown  # *shown_as* says how the pages are shown
        del cache_dir
        del metadata_only  # athenaeum#1789: FTS5-only knob, no-op here (Protocol-shared param)
        if wiki_dir is None or not local.probe(wiki_dir).is_dir:
            return []

        store = store if store is not None else open_store(None, wiki_dir)
        if not store.capabilities.cheap_local_scan:
            raise KeywordScanNotSupportedError(
                f"KeywordBackend cannot query {wiki_dir}: this surface does "
                "not declare cheap_local_scan, so a full-corpus scan on every "
                "query (design note §3.1 W2) would be an unbounded round-trip "
                "rather than a cheap local re-read. Use the FTS5 backend "
                "instead — it builds a persisted index rather than "
                "rescanning the store on every query."
            )

        tokens = tokenize_keyword_query(query)
        if not tokens:
            return []

        # Issue athenaeum#964: the keyword backend has no persisted index (it scans
        # frontmatter fresh every query), so honoring the type filter needs no
        # index change at all — just an extra predicate on the same
        # already-parsed ``fm`` dict, checked BEFORE scoring so a non-matching
        # page never enters ``scored`` and cannot occupy a top-n slot (same
        # "pushed inside the query" rule, not a
        # post-filter over the sorted/truncated result list).
        normalized_types = normalize_type_filter(type_filter)

        excluded = exclude or set()
        scored: list[tuple[float, str, str]] = []
        wiki_dir_view = dir_view(wiki_dir)
        wiki_pages = wiki_dir_view.pages
        once: dict[Any, Any] = {}  # scoring every page is one scan; a hit is read again
        for rel_path in _md_relpaths(wiki_dir_view):
            # Issue athenaeum#898: directory-segment-aware exclusion (not just
            # md_file.name) — see _wiki_relpath_excluded's docstring for why
            # a filename-only check missed wiki/_quarantine/... entirely.
            if _wiki_relpath_excluded(rel_path):
                continue
            rel = rel_path.as_posix()
            if rel in excluded:
                continue
            if readable is not None and not readable(rel):
                continue
            try:
                with scan_checks(once):
                    raw = wiki_pages.read(rel)
                if raw is None:
                    continue
                text = raw.decode("utf-8")
            except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
                continue

            fm, body = parse_frontmatter(_indexed_text(text))
            scored_as = fm, body
            if shown_as is not None:
                fm, body = shown_as(fm), shown_as(body)
                scored_as = searched_marks(fm), searched_marks(body)
            # Issue athenaeum#191: skip inactive members (deprecated). Issue athenaeum#1493:
            # a declared ``superseded_by`` no longer skips here — it stays a
            # candidate and is demoted + marked at render (see
            # ``_is_recall_inactive``'s updated docstring).
            # Issue athenaeum#308 slice 3: also skip pages outside their validity window
            # relative to ``as_of`` (default today) — the query-time as-of view.
            # Issue athenaeum#904: ``_is_recall_inactive`` lets an expired
            # ``bucket: daily`` page stay recall-visible for currency ranking
            # instead of being hard-dropped here.
            if _is_recall_inactive(fm, as_of):
                continue
            # Issue athenaeum#427: belt-and-suspenders — a ``pii: true``-flagged page is
            # excluded from keyword recall too, even though this backend scans
            # on query rather than a pre-built index.
            if is_pii_flagged(fm):
                continue
            # Issue athenaeum#716: a page-level ``embedded: false`` override (a
            # wiki-dedup fold tombstone, or athenaeum#718's cold-tier demotion)
            # is excluded from this backend's scan-on-query results too, even
            # though ``build_index`` treats ``embedded`` as inert here (see its
            # docstring) — the override means "excluded from every index",
            # not merely "not embedded into vectors", so the scan-on-query
            # keyword backend must honor it exactly like FTS5/vector do at
            # their own index build.
            if page_embedding_disabled(fm):
                continue
            if normalized_types is not None and resolve_page_type(fm) not in normalized_types:
                continue
            score = score_keyword_page(tokens, *scored_as)
            if score > 0:
                name = fm.get("name") or rel_path.stem
                scored.append((score, rel, str(name)))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [(fname, name, score) for score, fname, name in scored[:n]]


# ---------------------------------------------------------------------------
# Backend registry
# ---------------------------------------------------------------------------

_BACKENDS: dict[str, type[SearchBackend]] = {
    "fts5": FTS5Backend,
    "vector": VectorBackend,
    "keyword": KeywordBackend,
}


def _wiki_at(store: storage.StorageFacade, location: str | None) -> storage.Resolved:
    """*store*'s wiki at *location* (``None``: the default wiki), athenaeum#3919.

    The search functions take the store and the name of the location their wiki is in,
    and read the wiki's directory from the store.
    """
    return storage.Resolved(store, storage.DEFAULT_ADAPTER_NAME if location is None else location)


def get_backend(name: str, **kwargs: Any) -> SearchBackend:
    """Return a backend instance by name. Raises ``KeyError`` for unknown names.

    ``kwargs`` are forwarded to the backend's constructor (issue athenaeum#542) — e.g.
    ``get_backend("vector", embedding_model="...")`` — so callers that need a
    non-default constructor arg go through the registry instead of
    instantiating a concrete backend class directly.
    """
    cls = _BACKENDS.get(name)
    if cls is None:
        raise KeyError(
            f"Unknown search backend {name!r}. "
            f"Available: {', '.join(sorted(_BACKENDS))}"
        )
    return cls(**kwargs)


# Issue athenaeum#1492 (direction mechanism) / athenaeum#1571 (vector gate opened):
# the relevance-floor MECHANISM (not the tuning -- see
# ``athenaeum.recall_settings.resolve_recall_relevance_floor``, which resolves the
# ``floor`` value this compares against and documents which of the issue's
# open design questions this shape settles at the mechanism level, and which
# stay genuinely open). Kept tiny and separate from each backend's ``query``
# so a caller filters hits from ANY backend the same way, without teaching
# every backend its own floor-comparison logic.
def meets_relevance_floor(backend_name: str, score: float, floor: float | None) -> bool:
    """Whether *score* clears *floor* for *backend_name* (issue athenaeum#1492).

    ``floor=None`` always returns ``True`` -- the floor's INACTIVE state.
    Shipping the floor inactive by default is the acceptance criterion, so
    every caller must be able to pass ``floor=None`` and get back exactly the
    hits it was given, unfiltered.

    Comparison direction is BACKEND-NATIVE, never normalized across backends
    (one of the two open design questions this mechanism settles rather than
    leaves ambiguous -- see ``resolve_recall_relevance_floor``'s docstring).
    Each recognized backend gets its OWN branch rather than a directional
    fallback, precisely because a fallback silently misjudges the next
    backend added here -- athenaeum#1571 is that failure, caught before it
    reached a live floor: ``"vector"`` fell through the old
    higher-is-better ``else`` and would have inverted every comparison the
    moment gate 1 (:func:`athenaeum.recall_settings.resolve_recall_relevance_floor`)
    let a vector floor through.

    * ``"fts5"`` -- :meth:`FTS5Backend.query` returns SQLite FTS5's ``rank``
      column verbatim, which follows the bm25 convention that a MORE
      NEGATIVE value is a BETTER match. A hit clears the floor when its score
      is AT OR BELOW it (``score <= floor``).
    * ``"vector"`` (athenaeum#1571) -- :meth:`VectorBackend.query` returns
      chromadb cosine DISTANCE (documented "Return [(id, distance)]"; also
      documented lower-is-better in ``mcp_server.py``'s ``recall`` tool
      docstring), so -- like ``fts5`` -- a hit clears the floor when its
      score is AT OR BELOW it (``score <= floor``).
    * ``"keyword"`` -- higher-is-better, so a hit clears the floor when its
      score is AT OR ABOVE it (``score >= floor``). :meth:`KeywordBackend.query`
      only ever returns positive scores (``score > 0`` is already enforced
      there), so this is the correct comparison for it.
    * any other ``backend_name`` raises :class:`ValueError` -- there is no
      safe direction to default an unrecognized backend to (see athenaeum#1571
      above), so a future backend MUST add its own branch here rather than
      be silently misjudged by a fallback.
    """
    if floor is None:
        return True
    if backend_name == "fts5":
        return score <= floor
    if backend_name == "vector":
        return score <= floor
    if backend_name == "keyword":
        return score >= floor
    raise ValueError(
        f"meets_relevance_floor: unrecognized backend_name {backend_name!r} "
        "(expected 'fts5', 'keyword', or 'vector')"
    )


# Issue athenaeum#1783: the ONE cap rule, shared by the UserPromptSubmit hook
# and the MCP ``recall`` tool -- see ``athenaeum.recall_settings.resolve_recall_cap_ceiling``
# for the push path's derived ceiling and ``docs/design/recall-architecture.md``
# for the wider design. Issue athenaeum#2458 made that sentence true of every
# surface rather than just these two: ``resolve_recall_cap_ceiling``
# (``ATHENAEUM_RECALL_CAP_CEILING`` env > ``recall.cap.ceiling`` yaml >
# ``RECALL_CAP_CEILING_DEFAULT``) is now the only place the push-path ceiling
# is derived -- the Codex Tier-2 adapter and the Claude Code adapter delegate
# to it instead of reading the bare constant and the env respectively, and
# ``examples/claude-code/session-start-recall.sh`` caches ITS yaml value.
# ``athenaeum.recall_settings.resolve_search_backend`` (yaml ``search_backend`` > the
# shipped default) is the matching single rule for WHICH backend answers.
#
# Kept tiny and score-agnostic, matching
# ``meets_relevance_floor``'s / ``reciprocal_rank_fusion``'s own shape: the
# CALLER applies the relevance floor to *hits* BEFORE calling this (this
# function never re-derives or re-checks a floor), and the caller decides
# *limit* (the push-path ceiling for the hook, ``top_k`` for an explicit
# ``recall`` call -- AC1). It never re-ranks: *hits* are sliced in the order
# they arrive, so a caller's own relevance ordering is preserved exactly.
def apply_relevance_cap(
    hits: Sequence[tuple[str, str, float]],
    limit: int,
    *,
    type_of: Callable[[tuple[str, str, float]], str | None] | None = None,
) -> tuple[list[tuple[str, str, float]], dict[str, int]]:
    """Slice *hits* to *limit*, and tally what was withheld by type.

    Returns ``(kept, withheld_by_type)``:

    * ``kept`` -- the first ``min(limit, len(hits))`` hits, in the same
      order they were given. Never more than *limit*, and never re-ordered.
    * ``withheld_by_type`` -- one entry per entity type name among the hits
      BEYOND *limit*, mapping to how many of that type were withheld. A
      withheld hit with no resolvable type counts as ``"page"`` (AC2) --
      this is what *type_of* returning ``None`` (or not being supplied at
      all) means, matching :func:`athenaeum.models.resolve_page_type`'s own
      ``""``-for-untyped convention (an empty string is also folded to
      ``"page"``).

    *type_of* is called ONLY for hits past *limit* -- never for a kept hit,
    and never for a hit that clears the floor but sits inside *limit*. This
    is deliberate, not an incidental optimization: a caller whose "type" is
    expensive to resolve (:mod:`athenaeum.recall_service`'s caller reads a
    page's on-disk frontmatter) only pays that cost for the withheld tail,
    which is bounded by how far past *limit* the fetch window reached --
    never for the corpus, and never for a hit that is about to be rendered
    with its type resolved anyway. Omitting *type_of* entirely folds every
    withheld hit to ``"page"``, which is still a correct (if coarser)
    breakdown. The caller that used to omit it was the retired shell hook's
    SQL/awk path, which had no Python type resolver to call and tallied
    withheld-by-type from its own SQL ``type`` column; since athenaeum#1363
    the sidecar reaches this function like every other caller.
    """
    kept = list(hits[:limit])
    withheld_by_type: dict[str, int] = {}
    for hit in hits[limit:]:
        raw_type = type_of(hit) if type_of is not None else None
        entity_type = raw_type or "page"
        withheld_by_type[entity_type] = withheld_by_type.get(entity_type, 0) + 1
    return kept, withheld_by_type


# Issue athenaeum#1792: reciprocal rank fusion for the vector-backend hybrid
# dispatch. Kept tiny and score-agnostic, matching ``meets_relevance_floor``'s
# own "mechanism, not tuning" shape -- the CALLER (``athenaeum.recall_service``'s
# vector dispatch block) decides which two lists to fuse, applies each input
# list's own relevance floor BEFORE calling this, and truncates the result to
# ``top_k`` via this function's own ``n``. The floor is never applied to the
# fused score this function returns.
_DEFAULT_RRF_K = 60


def fts5_index_available(cache_dir: Path) -> bool:
    """Whether an FTS5 index exists at *cache_dir* (issue athenaeum#1792).

    A cheap ``is_file`` check on the same DB file :class:`FTS5Backend` reads
    and writes (``_DB_NAME``), exposed here rather than making a caller in
    another module reach for that private constant directly. Used by the
    vector-backend hybrid dispatch to decide whether an FTS5 side list can
    be fetched at all -- a live deployment that opted a caller into the
    vector backend may never have built an FTS5 index (the hook's own
    comments note vector-only deployments are real, not hypothetical), and
    hybrid fusion must degrade to vector-only ranking with a logged warning
    in that case rather than raising or silently building one on a read path.
    """
    return _index_present(cache_dir)


#: Default weight applied to the ``secondary`` list's contribution in
#: :func:`reciprocal_rank_fusion` (issue athenaeum#1800 / athenaeum#1789
#: cross-lane regression) -- kept at ``1.0`` (a no-op).
#:
#: The measurement notes that used to live on these three constants (a
#: sweep against four athenaeum#1789 cross-lane regressions, "MEASURED
#: against the four...") were taken through pytest's DEFAULT (offline)
#: selection, where the module-scoped corpus/index fixture in
#: ``tests/evals/test_recall_covers_grep.py`` is built against the REAL
#: embedder while the per-probe queries it measured ran through the
#: function-scoped offline lexical-hash stand-in -- a mismatched
#: instrument, not a stand-in for the real model (issue athenaeum#1800's
#: Motivation has the full mechanism, including a per-call embedder-call
#: count that confirms it directly). Those tables are SUPERSEDED by a
#: real-embedder re-sweep (``scripts/sweep_recall_hybrid_fusion.py``,
#: committed output at ``docs/measurements/recall-hybrid-fusion-sweep.md``,
#: run via ``tests/evals/test_recall_covers_grep_real_embedder.py``'s own
#: correctly-gated fixture): this knob stays at ``1.0`` because no value in
#: the issue's swept grid (``{0.5, 0.75, 1.0, 1.5, 2.0, 3.0}``) changed the
#: real-model failure count once
#: :data:`athenaeum.recall_settings.RECALL_HYBRID_GUARD_RANK_DEFAULT` was at its own
#: winning value -- see that sweep table for the full grid. The VALUE lives
#: in :data:`athenaeum.recall_settings.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT` (the config
#: resolver, a lower layer, never imports this module).

#: Default own-list-rank threshold (1-indexed, inclusive) below which a
#: SINGLE-list hit is protected from being crowded out of the fused top-k
#: by a BOTH-list hit, in :func:`reciprocal_rank_fusion` (issue athenaeum#1800
#: / athenaeum#1789 cross-lane regression). See that function's docstring
#: for the mechanism.
#:
#: ``1`` (issue athenaeum#1800) -- see
#: :data:`athenaeum.recall_settings.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT`'s comment for
#: why the PRE-athenaeum#1800 measurement notes this constant used to carry
#: are superseded. Re-swept directly on the real embedder:
#: ``guard_rank=1`` strictly reduces the real-model failure count (6 -> 5,
#: clearing ``medium/portal_design_reviewer`` -- a coverage crowd-out where
#: protecting the expected page's own strong single-list rank was exactly
#: what let it clear the fused top-5) with no regression on any
#: real-model-passing case (winner rule (a)). Winner rule (b) -- "no
#: movement in the default (offline stand-in) selection's pass/xfail set"
#: -- does NOT hold: that claim was re-confirmed on ``scale_fixture``'s
#: OWN pre-athenaeum#1851 mismatched instrument (module-scoped fixture
#: building the vector index with the REAL model while every query used
#: the offline stand-in), which happened to hide this knob's effect too.
#: Re-measured on the athenaeum#1851-corrected, fully-offline instrument
#: (``guard_rank=0`` vs ``=1``, two full runs of ``pytest
#: tests/evals/test_recall_covers_grep.py -k medium``): going from ``0`` to
#: ``1`` clears ``medium/portal_design_reviewer`` and
#: ``medium/spend_approver_named`` but newly fails
#: ``medium/regional_office_onboarding_lesson`` -- net one FEWER default-
#: selection failure at ``guard_rank=1`` (6 vs 7), so rule (a) still
#: selects ``1`` on its own; rule (b) is simply not the reason anymore.
#: ``guard_rank=2`` or ``3`` (the rest of the issue's swept grid) regress --
#: newly crowds out the ``person_not_repo``/``repo_not_person``
#: disambiguation guard at BOTH scales, the same protect-too-much mechanism
#: the athenaeum#1789 stand-in sweep found, now reproduced on the real
#: model. See ``docs/measurements/recall-hybrid-fusion-sweep.md`` for the
#: full table. Value lives in
#: :data:`athenaeum.recall_settings.RECALL_HYBRID_GUARD_RANK_DEFAULT` (layering).

#: RRF ``k`` the vector-backend hybrid dispatch actually uses (issue
#: athenaeum#1800 / athenaeum#1789), distinct from :data:`_DEFAULT_RRF_K`
#: (``60``, kept as :func:`reciprocal_rank_fusion`'s own default so any
#: OTHER direct caller/test stays byte-identical).
#:
#: See :data:`athenaeum.recall_settings.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT`'s comment
#: for why the PRE-athenaeum#1800 measurement notes this constant used to
#: carry are superseded. Re-swept directly on the real embedder, at the now-shipped
#: ``guard_rank=1``: every ``k`` in the issue's grid
#: (``{10, 20, 30, 60}``) produced the SAME real-model failure count --
#: kept at the RRF-standard ``60`` (this issue's winner-rule tie-break
#: prefers larger ``k`` among ties, and ``60`` is both the largest swept
#: value and :func:`reciprocal_rank_fusion`'s own default) rather than
#: moved. See ``docs/measurements/recall-hybrid-fusion-sweep.md`` for the
#: full table. Value lives in :data:`athenaeum.recall_settings.RECALL_HYBRID_K_DEFAULT`
#: (layering); it is asserted equal to :data:`_DEFAULT_RRF_K` so the two
#: never drift apart silently.
_DEFAULT_HYBRID_K = RECALL_HYBRID_K_DEFAULT
assert _DEFAULT_HYBRID_K == _DEFAULT_RRF_K


def reciprocal_rank_fusion(
    primary: Sequence[tuple[str, str, float]],
    secondary: Sequence[tuple[str, str, float]],
    *,
    n: int,
    k: int = _DEFAULT_RRF_K,
    secondary_weight: float = 1.0,
    guard_rank: int = 0,
) -> list[tuple[str, str, float]]:
    """Fuse two ranked ``(filename, name, score)`` hit lists (issue athenaeum#1792).

    Reciprocal rank fusion: a hit's fused score is
    ``1/(k+rank_primary) + secondary_weight * 1/(k+rank_secondary)`` summed
    over every input list it appears in (1-indexed rank within that list; a
    list a hit is absent from contributes 0 for that list). Chosen over any
    cross-backend score normalisation because it needs none -- FTS5's bm25
    ``rank`` and chromadb's cosine distance are different scales with
    different "better" directions (see :func:`meets_relevance_floor`), and
    RRF only ever looks at each hit's POSITION within a list, never its raw
    score.

    ``k=60`` is the standard RRF constant from the original paper (Cormack
    et al. 2009) -- large enough that a hit's exact rank within the top few
    matters less than simply appearing in both lists, which is the whole
    point of fusing here: a proper-noun page FTS5 ranks #1 and vector ranks
    outside its top 5 (or not at all) still surfaces, because it is present
    in one full-weight list rather than diluted-to-absent in the other.

    ``secondary_weight`` (default ``1.0``, a no-op) down-weights the
    ``secondary`` list's contribution relative to ``primary``'s full
    ``1.0`` weight -- an independent lever, off by default; see
    :data:`athenaeum.recall_settings.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT`'s comment for
    why a uniform down-weight is NOT this function's fix for the crowding
    problem below (it breaks far more than it fixes).

    ``guard_rank`` (issue athenaeum#1800 / athenaeum#1789's cross-lane
    regression; default ``0``, meaning OFF -- pass
    :data:`athenaeum.recall_settings.RECALL_HYBRID_GUARD_RANK_DEFAULT` to enable,
    which the vector-backend hybrid dispatch does) is RANK-GUARDED FUSION: a
    hit present in ONLY ONE input list, ranked at or better than
    ``guard_rank`` (1-indexed) WITHIN THAT LIST, is placed ahead of every
    hit present in BOTH lists,
    regardless of raw fused score -- equivalently, "a both-list hit may
    only outrank a single-list hit when that single-list hit's own rank is
    worse than ``guard_rank``". Guarded hits are ordered among themselves
    by own rank (best first); every other hit (every both-list hit, and
    any single-list hit ranked worse than ``guard_rank``) is ordered by
    fused score, after all guarded hits.

    This targets a specific failure mode plain (unweighted) RRF has: once
    ATHENAEUM#1789's FTS5 body-indexing widened FTS5's OWN ranking surface,
    several PAGES FTS5 now ranks moderately well (but does not rank #1)
    started appearing in BOTH lists, and their SUMMED score (roughly double
    a single-list hit's own contribution) could outscore a page ranked
    strongly -- #1, #2, or #3 -- in only ONE list. Concretely: a page
    (``repo-rowanwrenfield``) that vector alone correctly EXCLUDES from its
    own top ranks, once also picked up moderately by FTS5, summed enough
    score to re-enter the fused top-k and defeat the
    ``person_not_repo``/``repo_not_person`` disambiguation guard; the same
    mechanism, in the opposite direction, pushed pages vector or FTS5
    ranked #1-#3 on their OWN out of the fused top-k entirely. Guarding
    preserves fusion's whole point for every OTHER case -- a moderately
    (rank 4+) single-listed hit can still be rescued by summing with a
    second list, and a both-list hit still normally outranks a WEAK
    single-list hit -- while protecting a list's own high-confidence,
    single-source signal from being outvoted by a coalition of
    moderately-ranked agreement.

    A hit present in both lists is deduplicated by ``filename`` (the search
    backend's hit key); its rendered ``name`` is taken from whichever list
    it first appears in, ``primary`` before ``secondary`` -- both backends
    render the same page identically (issue athenaeum#1344's invariant), so
    this is a tie-break with no observable effect, not a real choice.

    Returns at most ``n`` hits. With ``guard_rank=0`` (default): ordered by
    fused score descending, a tie keeping insertion order (``primary`` hits
    before new ``secondary``-only hits), Python's stable sort applied to a
    dict built in that same order -- byte-identical to this parameter not
    existing. With ``guard_rank>0``: guarded single-list hits first (by own
    rank ascending), then every other hit by fused score descending.
    """
    scores: dict[str, float] = {}
    rendered: dict[str, str] = {}
    primary_rank: dict[str, int] = {}
    secondary_rank: dict[str, int] = {}
    for rank, (filename, name, _score) in enumerate(primary, start=1):
        scores[filename] = scores.get(filename, 0.0) + 1.0 / (k + rank)
        rendered.setdefault(filename, name)
        primary_rank[filename] = rank
    for rank, (filename, name, _score) in enumerate(secondary, start=1):
        scores[filename] = scores.get(filename, 0.0) + secondary_weight / (k + rank)
        rendered.setdefault(filename, name)
        secondary_rank[filename] = rank

    if guard_rank <= 0:
        fused = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        return [(filename, rendered[filename], score) for filename, score in fused[:n]]

    def sort_key(filename: str) -> tuple[int, int, float]:
        p_rank = primary_rank.get(filename)
        s_rank = secondary_rank.get(filename)
        is_single = (p_rank is None) != (s_rank is None)  # exactly one present
        own_rank = p_rank if p_rank is not None else s_rank
        guarded = is_single and own_rank is not None and own_rank <= guard_rank
        if guarded:
            assert own_rank is not None  # narrows for mypy; guarded implies not None
            return (0, own_rank, -scores[filename])
        return (1, 0, -scores[filename])

    ordered = sorted(scores.keys(), key=sort_key)
    return [(filename, rendered[filename], scores[filename]) for filename in ordered[:n]]


# ---------------------------------------------------------------------------
# Convenience functions for shell hook scripts
# ---------------------------------------------------------------------------


def _coerce_as_of(as_of: date | str | None) -> date | None:
    """Coerce an ``as_of`` argument (ISO string or ``date``) to a ``date``.

    Convenience for shell-hook / CLI callers that pass ``as_of`` as an
    ISO-8601 ``YYYY-MM-DD`` string. ``None`` and ``date`` pass through. A
    non-empty unparseable string raises ``ValueError`` — unlike the fail-open
    frontmatter parse, an operator explicitly asking for an as-of view with a
    bad date should get a loud error, not a silent today-view.
    """
    if as_of is None or isinstance(as_of, date):
        return as_of
    return date.fromisoformat(as_of.strip())


def build_fts5_index(
    store: storage.StorageFacade,
    cache_dir: str | Path,
    *,
    location: str | None = None,
    indexed_roots: Iterable[str | IndexedRoot] | None = None,
    incremental: bool = True,
    include_globs: Iterable[str] | None = None,
    exclude_globs: Iterable[str] | None = None,
    as_of: date | str | None = None,
    full_rehash_max_age_days: float = _DEFAULT_FULL_REHASH_MAX_AGE_DAYS,
    config: dict[str, Any] | None = None,
    lock_wait: float | None = None,
) -> int:
    """Build an FTS5 index. Callable from shell hooks via ``python3 -c``.

    ``indexed_roots`` accepts the same list as
    :meth:`FTS5Backend.build_index` (additional intake directories
    scanned recursively, e.g. ``~/knowledge/raw/auto-memory``).
    ``incremental`` (default ``True``, issue athenaeum#348) applies only the
    add/change/delete delta; pass ``False`` to force a full rebuild.

    ``as_of`` (issue athenaeum#308) builds an as-of *rewind* index: pass an ISO date
    string or a ``date`` to reflect the knowledge base as it stood then
    (always a full build). ``None`` (default) means today.
    ``full_rehash_max_age_days`` (issue athenaeum#373) sets the periodic full-re-hash
    backstop for the stat pre-filter.
    *lock_wait* is how many seconds to wait for another build, ``None`` for the default;
    after that :class:`IndexBusy` is raised.
    """
    refuse_folder_as_store("build_fts5_index", store)
    wait: dict[str, Any] = {} if lock_wait is None else {"lock_wait": lock_wait}
    roots: list[IndexedRoot] | None = (
        [Path(r) if isinstance(r, (str, os.PathLike)) else r for r in indexed_roots]
        if indexed_roots
        else None
    )
    return FTS5Backend().build_index(
        store,
        Path(cache_dir),
        location=location,
        indexed_roots=roots,
        incremental=incremental,
        include_globs=include_globs,
        exclude_globs=exclude_globs,
        as_of=_coerce_as_of(as_of),
        full_rehash_max_age_days=full_rehash_max_age_days,
        config=config,
        **wait,
    )


def query_fts5_index(
    query: str,
    cache_dir: str | Path,
    *,
    n: int = 3,
    exclude: set[str] | None = None,
) -> list[tuple[str, str, float]]:
    """Query the FTS5 index. Callable from shell hooks via ``python3 -c``."""
    return FTS5Backend().query(query, Path(cache_dir), n=n, exclude=exclude)


def build_vector_index(
    store: storage.StorageFacade,
    cache_dir: str | Path,
    *,
    location: str | None = None,
    indexed_roots: Iterable[str | IndexedRoot] | None = None,
    incremental: bool = True,
    include_globs: Iterable[str] | None = None,
    exclude_globs: Iterable[str] | None = None,
    embedding_model: str | None = None,
    as_of: date | str | None = None,
    full_rehash_max_age_days: float = _DEFAULT_FULL_REHASH_MAX_AGE_DAYS,
    config: dict[str, Any] | None = None,
    lock_wait: float | None = None,
    only_update: bool = False,
) -> int:
    """Build a chromadb vector index. Callable from shell hooks.

    ``indexed_roots`` accepts the same list as
    :meth:`VectorBackend.build_index`. ``incremental`` (default ``True``,
    issue athenaeum#348) re-embeds only the delta. ``embedding_model`` (issue athenaeum#315
    seam) defaults to ``all-MiniLM-L6-v2`` — the documented default is not
    changed here; swapping it forces a one-time full re-embed. ``as_of``
    (issue athenaeum#308) builds an as-of *rewind* index — see :func:`build_fts5_index`.
    ``full_rehash_max_age_days`` (issue athenaeum#373) sets the periodic full-re-hash
    backstop for the stat pre-filter.
    *lock_wait* and *only_update* are :meth:`VectorBackend.build_index`'s.
    """
    refuse_folder_as_store("build_vector_index", store)
    options: dict[str, Any] = {} if lock_wait is None else {"lock_wait": lock_wait}
    if only_update:
        options["only_update"] = True
    roots: list[IndexedRoot] | None = (
        [Path(r) if isinstance(r, (str, os.PathLike)) else r for r in indexed_roots]
        if indexed_roots
        else None
    )
    return get_backend("vector", embedding_model=embedding_model).build_index(
        store,
        Path(cache_dir),
        location=location,
        indexed_roots=roots,
        incremental=incremental,
        include_globs=include_globs,
        exclude_globs=exclude_globs,
        as_of=_coerce_as_of(as_of),
        full_rehash_max_age_days=full_rehash_max_age_days,
        config=config,
        **options,
    )


def query_vector_index(
    query: str,
    cache_dir: str | Path,
    *,
    n: int = 3,
    exclude: set[str] | None = None,
) -> list[tuple[str, str, float]]:
    """Query the chromadb vector index. Callable from shell hooks."""
    return get_backend("vector").query(query, Path(cache_dir), n=n, exclude=exclude)


def list_surface_derived_data(cache_dir: str | Path, surface: str) -> dict[str, list[str]]:
    """List the derived data held for one surface (athenaeum#2990, design note §9).

    Returns ``{"fts5": [...], "vector": [...]}`` of indexed names. The vector
    side is only opened when a vector index exists.
    """
    cache = Path(cache_dir)
    return {
        "fts5": FTS5Backend().list_surface(cache, surface),
        "vector": (
            VectorBackend().list_surface(cache, surface)
            if _vector_dir_present(cache)
            else []
        ),
    }


def remove_surface_derived_data(cache_dir: str | Path, surface: str) -> dict[str, int]:
    """Remove every search row and embedding derived from one surface.

    athenaeum#2990. Never reads or rewrites another surface's rows. An install
    whose vector index exists but whose chromadb is missing raises rather than
    silently leaving the embeddings behind.
    """
    cache = Path(cache_dir)
    return {
        "fts5": FTS5Backend().remove_surface(cache, surface),
        "vector": (
            VectorBackend().remove_surface(cache, surface)
            if _vector_dir_present(cache)
            else 0
        ),
    }


def remove_pages_derived_data(cache_dir: str | Path, names: Collection[str]) -> int:
    """Remove the search rows and the embeddings of the wiki pages *names*.

    For pages that became private (athenaeum#4486). Costs no embedding. An install whose
    vector index exists and cannot be opened raises, as :func:`remove_surface_derived_data`
    does: the embeddings are then still there.
    """
    cache = Path(cache_dir)
    removed = FTS5Backend().remove_pages(cache, names)
    if _vector_dir_present(cache):
        with _vector_write_lock(cache):
            collection = VectorBackend()._open_collection(cache)
            if collection is None:
                raise RuntimeError(f"the vector index at {cache / _VECTOR_DIR} cannot be opened")
            collection.delete(ids=sorted(names))
            _write_generation(cache / _VECTOR_DIR)
            _prune_manifest(cache / _VECTOR_MANIFEST, frozenset(names).__contains__)
    return removed


# ---------------------------------------------------------------------------
# Is the index on disk current? (what a reindex would find, without running it)
# ---------------------------------------------------------------------------


def drop_gone_vectors(cache_dir: Path, *, lock_wait: float | None = None) -> int:
    """Remove the embeddings of pages that are gone, when the rest is left to a later build.

    Costs no embedding. "Gone" is read from the FTS5 manifest beside it, which the caller
    has just brought up to date. The number of pages removed; an index that cannot be
    opened keeps them and is reported by the build that replaces it.
    """
    with _vector_write_lock(cache_dir, lock_wait):
        manifest_path = cache_dir / _VECTOR_MANIFEST
        fts5 = _load_manifest(cache_dir / _FTS5_MANIFEST)
        if fts5 is None or not _vector_dir_present(cache_dir):
            return 0
        held = _manifest_hashes(_load_manifest(manifest_path))
        gone = sorted(held.keys() - _manifest_hashes(fts5).keys())
        if not gone:
            return 0
        collection = VectorBackend()._open_collection(cache_dir)
        if collection is None:
            return 0
        # First the manifest: it must not vouch for a page that comes back unchanged.
        _mark_unindexed(manifest_path, gone)
        collection.delete(ids=gone)
        _write_generation(cache_dir / _VECTOR_DIR)
        return len(gone)


def index_is_of_another_wiki(
    store: storage.StorageFacade, cache_dir: Path, wiki_location: str | None = None
) -> bool:
    """Whether an index in *cache_dir* records a wiki folder other than the store's."""
    source = _wiki_source(storage.compile_wiki(store, wiki_location)[0])
    recorded = (_fts5_source(cache_dir), vector_source(cache_dir))
    return any(found is not None and found != source for found in recorded)


def index_reuse_state(
    cache_dir: Path | None,
    *,
    config: dict[str, object],
    backend: str | None,
) -> tuple[Path, str, dict[str, Any] | None, str | None]:
    """Resolve the index ``librarian.reindex`` would build and whether it is reusable.

    Returns ``(resolved_cache, backend_name, stored_manifest, blocker)``.
    ``blocker`` is the backend's own ``incremental_reuse_blocker`` answer:
    ``None`` when the on-disk index can be updated incrementally, otherwise
    the reason the build will rebuild it from scratch. Cheap by contract: no
    chromadb, no embedding model, one manifest read and a ``stat``.

    Shared by :func:`reindex_would_change` (the staleness preview),
    :func:`~athenaeum.librarian.session_end` (which refuses to run a full rebuild under its
    deadline, issue athenaeum#3320) and :func:`~athenaeum.librarian.reindex` (which tracks the
    full rebuild it owns), so all three agree about what "not reusable" means.
    """
    from athenaeum.config import resolve_embedding_model
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.recall_settings import resolve_search_backend

    resolved_cache = resolve_cache_dir(cache_dir)
    # Issue athenaeum#2458: one resolution rule, `resolve_search_backend`
    # (yaml > shipped default) — the old inline `fts5` fallback fired for
    # every library caller that hand-built a config dict.
    backend_name = backend or resolve_search_backend(config)
    # Issue athenaeum#2592: `reindex()` degrades a configured `vector`
    # backend to `fts5` when chromadb is not installed (the same promise
    # the generated `athenaeum.yaml`'s `search_backend` comment makes), and
    # the manifest it writes afterward is the `fts5` one -- never the
    # `vector` one, which never exists on that install. This preview MUST
    # mirror that same fallback decision before picking which manifest to
    # diff against, or it always diffs against a vector manifest that will
    # never exist, always reports "changed", and `session_end` never takes
    # the athenaeum#1456 idle fast path on a chromadb-free install: a
    # silent, permanent "reindex on every tick" regression, not a crash,
    # so no pre-existing test caught it (measured: three consecutive
    # `session_end` calls against an unchanged corpus all redid the full
    # reindex instead of short-circuiting).
    #
    # `importlib.util.find_spec` -- not `import chromadb` -- answers
    # "would `VectorBackend._get_chromadb()` succeed" without this cheap
    # preview paying the one cost its own docstring promises it never
    # pays: it must not itself import chromadb or load an embedding model.
    # `find_spec` only resolves the module's location; it does not execute
    # chromadb's `__init__.py` (which is where the real cost -- and the
    # real `ImportError` -- would come from).
    if backend_name == "vector" and importlib.util.find_spec("chromadb") is None:
        backend_name = "fts5"
    manifest_name = _VECTOR_MANIFEST if backend_name == "vector" else _FTS5_MANIFEST
    manifest_path = resolved_cache / manifest_name
    stored = _load_manifest(manifest_path)
    # MUST mirror what ``reindex`` -> ``build_*_index`` constructs, or the
    # embedding-model blocker compares against the wrong model.
    #
    # Note the ``"fts5"`` literal in the else branch — NOT ``backend_name``.
    # ``reindex`` is ``if backend_name == "vector": build_vector_index(...)
    # else: build_fts5_index(...)``, so EVERY non-``vector`` name (including
    # ``keyword``, and any typo) builds an FTS5 index. Asking
    # ``get_backend(backend_name)`` here would hand back ``KeywordBackend``
    # under ``search_backend: keyword``, whose blocker is unconditionally
    # ``None`` because *it* persists nothing — true of that class, false of
    # what ``reindex`` actually built. athenaeum#1459 would then survive
    # verbatim under that config. This mirrors ``manifest_name`` above, which
    # already resolves the same two-way split correctly.
    backend_obj = (
        get_backend("vector", embedding_model=resolve_embedding_model(config))
        if backend_name == "vector"
        else get_backend("fts5")
    )
    blocker = backend_obj.incremental_reuse_blocker(resolved_cache, stored)
    return resolved_cache, backend_name, stored, blocker


def full_rebuild_blocker(
    cache_dir: Path | None,
    *,
    config: dict[str, object],
    backend: str | None,
) -> tuple[str, str] | None:
    """``(backend_name, reason)`` when an EXISTING index needs a full rebuild.

    ``None`` when the index is reusable, and also when there is no index
    manifest at all: a first build is not a rebuild of an index recall is
    already serving from, and :func:`~athenaeum.librarian.session_end` keeps building it
    (issue athenaeum#3320 scopes the deferral to an index that exists).
    """
    _cache, backend_name, stored, blocker = index_reuse_state(
        cache_dir, config=config, backend=backend
    )
    if blocker is None or stored is None:
        return None
    return backend_name, blocker


class PendingPages(int):
    """How many pages a refresh would touch."""

    #: The vector index is current: only the FTS5 index beside it is not, and an FTS5
    #: build that keeps failing need not run the vector build again each time.
    only_fts5: bool = False


def reindex_would_change(
    store: storage.StorageFacade,
    *,
    wiki_location: str | None = None,
    cache_dir: Path | None,
    config: dict[str, object],
    backend: str | None,
) -> PendingPages | None:
    """Cheap dry-run preview of how many pages a reindex would touch (athenaeum#370).

    With the ``vector`` backend this counts a page that either index lacks, or holds
    an older copy of: a refresh keeps both current (athenaeum#4418), so an FTS5 index
    that is missing or behind is work to do even when the vector index is not.

    Diffs the current wiki against the vector/fts5 index manifest — the SAME
    ``added + changed + removed`` delta ``librarian.reindex`` would apply — but WITHOUT
    opening chromadb or loading any embedding model. The scan reuses the athenaeum#370
    stat pre-filter, so it re-hashes only changed files. Returns the delta count,
    or ``None`` when it cannot be computed cheaply (no wiki dir).

    Issue athenaeum#1459: a hash diff alone is a strict SUBSET of what the build
    treats as invalidating, so an index could be genuinely unusable — deleted
    outright, embedded under a superseded model, carrying a rolled metadata
    schema — while the manifest still matched the corpus and this returned 0
    forever. The build's own answer to "is this index usable as-is?" is now
    consulted first (``incremental_reuse_blocker``, shared with
    :meth:`~athenaeum.search.FTS5Backend.build_index` so the two cannot drift
    apart again); a blocker discards the manifest for the diff, which reports
    the whole corpus as pending — exactly what the full rebuild that follows
    will touch. Constructing the backend costs nothing: neither
    ``__init__`` opens a client or loads a model, and the blockers are a
    ``stat`` plus, on fts5, one ``PRAGMA user_version`` read.

    Issue athenaeum#1472: the stat pre-filter above is not a sound change
    oracle — an edit that preserves BOTH ``mtime`` and ``size`` leaves the
    stored hash in place. Both builds correct for that with athenaeum#373's
    periodic full re-hash; this preview honours the SAME interval (one shared
    :func:`~athenaeum.search._full_rehash_due`, so they cannot drift) by
    previewing a due re-hash as a full rebuild. The reindex that follows does
    the re-hash and stamps ``last_full_rehash_at``, which is what clears the
    condition and keeps the gate from wedging open.

    Degenerate case, accepted rather than engineered around: an unusable index
    over an EMPTY corpus reports 0, and the athenaeum#1456 gate
    (``bool(count)``) therefore skips the rebuild. There is nothing to index,
    so the only loss is that the empty index file is recreated one tick later
    than it could have been.

    Issue athenaeum#2592: mirrors :func:`~athenaeum.librarian.reindex`'s own chromadb-missing
    fallback (``vector`` → ``fts5``) via ``importlib.util.find_spec`` before
    picking which manifest to diff against — without this, a chromadb-free
    install diffs forever against a ``vector`` manifest that is never
    written (``reindex`` writes ``fts5``'s instead), always reports a
    pending change, and the athenaeum#1456 idle fast path never fires.

    A raw note indexed under another relevance policy counts as pending whether or
    not the check will remove it, so that a build runs and records the new policy
    (athenaeum#4492).

    *store* and *wiki_location* are :func:`~athenaeum.librarian.reindex`'s.
    """
    wiki_at, wiki_root, knowledge_root = storage.compile_wiki(store, wiki_location)
    import logging

    from athenaeum.config import (
        resolve_index_globs,
        resolve_reindex_full_rehash_max_age_days,
    )

    if not local.probe(wiki_root).is_dir:
        return None
    resolved_cache, backend_name, stored, blocker = index_reuse_state(
        cache_dir, config=config, backend=backend
    )
    indexed_roots = storage.resolve_indexed_surfaces(knowledge_root, config)
    include_globs, exclude_globs = resolve_index_globs(config)
    policy = _policy_for_build(wiki_at.store, wiki_at.location, indexed_roots)
    intake = _intake_prefixes(indexed_roots)
    recorded = stored  # what the last build wrote, whatever is previewed below

    def _unchecked(manifest: dict[str, Any] | None) -> set[str]:
        if _exclusions_changed(manifest, config):
            return set(_manifest_hashes(manifest))
        if not _policy_changed(manifest, policy):
            return set()
        return {n for n in _manifest_hashes(manifest) if _under_prefixes(n, intake)}

    if blocker is not None and stored is not None:
        # The build will refuse to reuse this index (athenaeum#1459) and rebuild it
        # from scratch, so preview it the way the build will see it: with no
        # usable manifest, which counts every current page as pending.
        logging.getLogger(__name__).info(
            "session-end: index at %s is not reusable (%s) — previewing a full "
            "rebuild (issue athenaeum#1459)",
            resolved_cache,
            blocker,
        )
        stored = None
    # Issue athenaeum#1472: the athenaeum#373 full-re-hash backstop. The scan
    # below reuses the athenaeum#370 stat pre-filter, so a content edit that
    # preserved BOTH ``mtime`` and ``size`` is neither re-read nor re-hashed
    # and reads as "nothing to do". Both builds correct for that periodically
    # by re-hashing every file once the backstop interval has elapsed; the
    # preview inherited the pre-filter without the correction, so on the idle
    # path such an edit was never detected at all — permanently, because
    # nothing else opens the gate for it.
    #
    # Previewing it the ``athenaeum#1459`` way (discard the manifest, so every
    # current page reads as pending) is what makes this SELF-LIMITING: the
    # reindex it triggers performs the full re-hash AND stamps a fresh
    # ``last_full_rehash_at``, which clears the condition for the next tick.
    # Re-hashing here instead (``prior=None`` with the manifest kept) would
    # not: this function performs no writes, so a zero delta would leave the
    # stamp untouched and every later tick would re-hash the whole corpus
    # forever — the athenaeum#1458 every-tick shape.
    #
    # ``<= 0`` ("always re-hash") is deliberately NOT a preview trigger, for
    # exactly that invariant: no rebuild can ever clear a condition that is
    # true the instant after it is stamped, so honouring it here would wedge
    # the gate open on every tick. The build still honours it on every build
    # it actually runs, which is what the setting asks for.
    max_age_days = resolve_reindex_full_rehash_max_age_days(knowledge_root, config)
    fts5_stored = None
    if backend_name == "vector":
        fts5_stored = _load_manifest(resolved_cache / _FTS5_MANIFEST)
        if get_backend("fts5").incremental_reuse_blocker(resolved_cache, fts5_stored):
            fts5_stored = None
    if stored is not None and _any_rehash_due((stored, fts5_stored), max_age_days):
        logging.getLogger(__name__).info(
            "session-end: index at %s has not had a full re-hash in %s days — "
            "previewing a re-hash of the whole corpus so a stat-preserving "
            "edit is finally caught (issue athenaeum#1472)",
            resolved_cache,
            max_age_days,
        )
        stored = None
    prior = _scan_prior(stored, fts5_stored) if stored is not None else None
    current_hashes = {
        name: h
        for name, _p, h, _t, _m, _s in _scan_indexed_records(
            wiki_at.store,
            indexed_roots,
            wiki_location=wiki_at.location,
            include_globs=include_globs,
            exclude_globs=exclude_globs,
            prior=prior,
            # MUST match what ``reindex`` -> ``build_*_index`` passes, or the
            # preview and the build disagree about which pages count. ``config``
            # gates the athenaeum#532 ``is_embedded`` filter inside
            # ``_scan_indexed_records``: without it the build drops pages whose
            # entity class routes to an ``embedded: false`` surface and writes a
            # manifest without them, while this scan counts them — so they read
            # as ``added`` in every diff, forever. Harmless while this was a
            # dry-run-only preview (a cosmetic count); load-bearing since
            # athenaeum#1456 made the diff GATE the reindex, where a permanent
            # non-zero delta means every idle tick rebuilds the whole index.
            config=config,
            policy=policy,
        )
    }
    stored_hashes = _manifest_hashes(stored)
    own = _delta_names(current_hashes, stored_hashes) | _unchecked(recorded)
    if backend_name != "vector":
        return PendingPages(len(own))
    beside = _delta_names(current_hashes, _manifest_hashes(fts5_stored))
    beside |= _unchecked(_load_manifest(resolved_cache / _FTS5_MANIFEST))
    pending = PendingPages(len(own | beside))
    pending.only_fts5 = bool(beside) and not own and stored is not None
    return pending


def _any_rehash_due(
    manifests: Iterable[dict[str, Any] | None], full_rehash_max_age_days: float
) -> bool:
    """Whether an index that exists is due its periodic full re-hash.

    Two indexes over the same pages are re-hashed together, when the first is due: one
    that re-read every page alone would see changes the other cannot (athenaeum#4418).
    """
    return full_rehash_max_age_days > 0 and any(
        found is not None and _full_rehash_due(found, full_rehash_max_age_days)
        for found in manifests
    )


def _delta_names(current_hashes: dict[str, str], stored_hashes: dict[str, str]) -> set[str]:
    """Every indexed name a build would add, redo or remove."""
    added, changed, removed = _compute_delta(current_hashes, stored_hashes)
    return {*added, *changed, *removed}


# ---------------------------------------------------------------------------
# Refresh every index the configured backend reads (athenaeum#4418)
# ---------------------------------------------------------------------------

#: How far the FTS5 index may trail the vector index before ``doctor`` calls it stale.
#: A refresh builds FTS5 first, so a healthy one is always a little older.
_FTS5_LAG_ALLOWED_SEC = 600.0


# Not a dataclass: older copies of the hook scripts load this file by path, without
# registering it as a module.
class IndexRefresh(NamedTuple):
    """What :func:`refresh_search_indexes` built."""

    #: The backend the caller's searches are served from.
    backend: str
    #: Pages in that backend's index.
    pages: int
    #: Intake folders indexed besides the wiki.
    extra_roots: int
    #: Why ``vector`` was not built, when ``chromadb`` is not installed.
    vector_unavailable: ImportError | None = None
    #: Why raw intake notes were left out: the relevance policy cannot be read.
    policy_problem: str | None = None


def _build_settings(store: storage.StorageFacade, config: dict[str, Any]) -> dict[str, Any]:
    """The settings both index builds share, so that both hold the same pages."""
    from athenaeum.config import resolve_reindex_full_rehash_max_age_days

    knowledge_root = storage.root_arg(store, "knowledge_root")
    include_globs, exclude_globs = resolve_index_globs(config)
    return {
        "indexed_roots": storage.resolve_indexed_surfaces(knowledge_root, config),
        "include_globs": include_globs,
        "exclude_globs": exclude_globs,
        "full_rehash_max_age_days": resolve_reindex_full_rehash_max_age_days(
            knowledge_root, config
        ),
        "config": config,
    }


def refresh_exact_name_index(
    store: storage.StorageFacade,
    cache_dir: Path,
    *,
    config: dict[str, Any],
    wiki_location: str | None = None,
    incremental: bool = True,
    as_of: date | str | None = None,
    settings: dict[str, Any] | None = None,
    lock_wait: float | None = None,
) -> int | Exception:
    """Bring the FTS5 index next to a vector index up to date.

    ``recall`` finds exact names and aliases there, whatever the backend. The number
    of pages in it, or the error, which is logged here and is the caller's to raise
    only when no other index serves searches. After an error the old rows still answer,
    but the manifest is gone, so that every check sees work to do.

    :class:`IndexBusy` is raised: that is no fault of the index, and the caller must
    not go on to record a refresh that did not happen.
    """
    try:
        wiki_at = storage.compile_wiki(store, wiki_location)[0]
        return build_fts5_index(
            wiki_at.store,
            cache_dir,
            location=wiki_at.location,
            incremental=incremental,
            as_of=as_of,
            lock_wait=lock_wait,
            **(settings or _build_settings(store, config)),
        )
    except (IndexBusy, storage.NoCallerError, storage.AccessDenied):
        raise
    except Exception as exc:  # noqa: BLE001 - the vector index must still be refreshed
        with contextlib.suppress(Exception), _fts5_build_lock(cache_dir, 0.0):
            _manifest_state(Path(cache_dir) / _FTS5_MANIFEST).delete()
        import logging

        logging.getLogger(__name__).warning(
            "the FTS5 index was not refreshed (%s: %s); recall may miss exact names and "
            "aliases until the next refresh",
            type(exc).__name__,
            exc,
        )
        return exc


def refresh_search_indexes(
    store: storage.StorageFacade,
    cache_dir: Path,
    *,
    backend: str | None = None,
    config: dict[str, Any] | None = None,
    wiki_location: str | None = None,
    incremental: bool = True,
    force_full: bool = False,
    as_of: date | str | None = None,
    lock_wait: float | None = None,
    only_update: bool = False,
) -> IndexRefresh:
    """Bring every index *backend* reads up to date: the one implementation.

    ``fts5`` reads one index. ``vector`` reads two: its own, and the FTS5 index, for
    keyword matches and exact names. Any other name builds FTS5. *backend* and
    *config* default to the store's own settings.

    FTS5 is built first. It takes a moment, while a vector build can run for minutes
    and be killed by a time limit; in this order exact names are current even then.
    An FTS5 failure is logged and does not stop the vector build. A vector failure is
    raised, after FTS5 is done. Each index has its own manifest, written last, so
    neither can vouch for the other.

    Without ``chromadb`` the FTS5 index is the one searches use: the result says so
    in :attr:`IndexRefresh.vector_unavailable`, and an FTS5 failure is raised.

    *force_full* rebuilds *backend*'s own index in full and leaves the other one
    incremental: it repairs a killed build of that index. ``incremental=False``
    rebuilds both.

    *lock_wait* is how many seconds each build waits for another one before it raises
    :class:`IndexBusy`; ``None`` is the default wait. With *only_update* the vector
    index is only ever updated: one that needs a full rebuild is left as it is and
    :class:`FullRebuildNeeded` is raised, after FTS5 is done.

    A refresh of every index the store's searches read settles what
    :mod:`athenaeum.index_refresh_owed` has recorded.
    """
    from athenaeum import index_refresh_owed
    from athenaeum.config import resolve_embedding_model
    from athenaeum.recall_settings import resolve_search_backend

    cache_dir = Path(cache_dir)
    wiki_at, _wiki_root, knowledge_root = storage.compile_wiki(store, wiki_location)
    seen = index_refresh_owed.seen(cache_dir, knowledge_root)
    if config is None:
        config = storage.load_config(knowledge_root)
    settings = _build_settings(store, config)
    _require_caller_for_intake(settings["indexed_roots"])
    extra_roots = len(settings["indexed_roots"])

    def _with_policy(result: IndexRefresh) -> IndexRefresh:
        recorded = [
            (_load_manifest(cache_dir / name) or {}).get(_POLICY_KEY)
            for name in (_FTS5_MANIFEST, _VECTOR_MANIFEST)
        ]
        if _POLICY_UNREADABLE not in recorded:
            return result
        problem = relevance_policy_problem(store, wiki_location=wiki_location)
        return result._replace(policy_problem=problem)

    configured = resolve_search_backend(config)
    if (backend or configured) != "vector":
        pages = build_fts5_index(
            wiki_at.store,
            cache_dir,
            location=wiki_at.location,
            incremental=incremental and not force_full,
            as_of=as_of,
            lock_wait=lock_wait,
            **settings,
        )
        if as_of is None and configured != "vector":
            index_refresh_owed.settle(cache_dir, knowledge_root, seen)
        return _with_policy(IndexRefresh("fts5", pages, extra_roots))
    manifests = [_load_manifest(cache_dir / name) for name in (_FTS5_MANIFEST, _VECTOR_MANIFEST)]
    if _any_rehash_due(manifests, settings["full_rehash_max_age_days"]):
        settings["full_rehash_max_age_days"] = -1.0  # due now, for both builds
    exact = refresh_exact_name_index(
        store,
        cache_dir,
        config=config,
        wiki_location=wiki_location,
        incremental=incremental,
        as_of=as_of,
        settings=settings,
        lock_wait=lock_wait,
    )
    options: dict[str, Any] = {} if lock_wait is None else {"lock_wait": lock_wait}
    if only_update:
        options["only_update"] = True
    try:
        built = IndexRefresh(
            "vector",
            build_vector_index(
                wiki_at.store,
                cache_dir,
                location=wiki_at.location,
                incremental=incremental and not force_full,
                embedding_model=resolve_embedding_model(config),
                as_of=as_of,
                **options,
                **settings,
            ),
            extra_roots,
        )
    except ImportError as exc:
        if isinstance(exact, Exception):
            raise exact from exc
        built = IndexRefresh("fts5", exact, extra_roots, vector_unavailable=exc)
    if as_of is None and not isinstance(exact, Exception):
        index_refresh_owed.settle(cache_dir, knowledge_root, seen)
    return _with_policy(built)


def fts5_behind_vector(cache_dir: str | Path) -> str | None:
    """Why the FTS5 index is behind the vector index beside it, ``None`` when it is not.

    Read from what the two builds recorded; no page is read. An FTS5 index
    is behind when it differs from the vector index and is clearly older; one that is
    newer waits for a vector build, which has its own checks.
    """
    cache = Path(cache_dir)
    if not _index_present(cache):
        return "there is no FTS5 index"
    fts5 = _load_manifest(cache / _FTS5_MANIFEST)
    if fts5 is None or local.probe(cache / f"{_DB_NAME}-journal").exists:
        return "the last build of the FTS5 index did not finish"
    built = vector_built_at(cache)
    changed_ns = local.probe(cache / _DB_NAME).mtime_ns
    if built is None or changed_ns is None:
        return None
    lag = built - changed_ns / 1e9
    vector = _load_manifest(cache / _VECTOR_MANIFEST)
    behind = _delta_names(_manifest_hashes(vector), _manifest_hashes(fts5))
    if not behind or lag <= _FTS5_LAG_ALLOWED_SEC:
        return None
    return (
        f"the FTS5 index is {int(lag // 60)} minutes older than the vector index and "
        f"differs from it on {len(behind)} page(s)"
    )
