# SPDX-License-Identifier: Apache-2.0
"""Recall: find, rank and render pages, and read one entity by uid.

The functions behind the ``recall`` and ``read_entity`` MCP tools and the
``athenaeum recall`` and ``athenaeum entity`` commands (athenaeum#3346). The
MCP server (:mod:`athenaeum.mcp_server`) and :mod:`athenaeum._cmd_query` call
in here; this module imports neither. It establishes no caller: a function
here is handed the store its surface opened, and :data:`REMOTE_CALL` is set by
the surface for the length of one call.

``recall_search``'s ``with_pii`` join runs strictly AFTER the ``recallable``
drop, so it can never be used to probe whether a record exists behind a page
the caller may not read (issue athenaeum#885).
"""

from __future__ import annotations

import functools
import json
import logging
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.config_core import resolve_cache_dir
from athenaeum.entity_index_cache import entity_index_for_uid, person_page_for_uid
from athenaeum.entity_schema import (
    EntityTypesNotUtf8,
    resolve_entity_classes_cached,
)
from athenaeum.footnote_markers import INLINE_MARKER_RE, resolve_markers
from athenaeum.models import (
    DEFAULT_SOURCE_TYPE,
    SOURCE_TYPES,
    AmbiguousPageUidError,
    parse_bucket,
    parse_frontmatter,
    parse_superseded_by,
    resolve_page_type,
    valid_until_expired,
    validity_bound_str,
)
from athenaeum.page_relations import read_relations
from athenaeum.person_registry import PersonRegistry
from athenaeum.raw_access import raw_files_shown
from athenaeum.recall_overflow import (
    matched_aliases,
    render_overflow_line,
    render_unmatched_names_line,
    unmatched_name_terms,
)
from athenaeum.recall_settings import (
    resolve_person_registry_root,
    resolve_push_token_budget,
    resolve_recall_hybrid,
    resolve_recall_hybrid_fts5_weight,
    resolve_recall_hybrid_guard_rank,
    resolve_recall_hybrid_k,
    resolve_recall_relevance_floor,
    resolve_recall_sub_pages_cap,
)
from athenaeum.request_context import REMOTE_CALL
from athenaeum.search import tokenize_keyword_query
from athenaeum.shown_text import uncompiled_view
from athenaeum.storage import (
    BackendKeyError,
    IndexedRoot,
    PageLocator,
    StorageFacade,
    as_indexed_surface,
    content_reader_for,
    dir_view,
    facade_for,
    is_excluded,
    is_recallable,
    local,
    resolve_locator_surfaces,
    storage_policy_configured,
    surface_read_permitted,
)

if TYPE_CHECKING:
    # Issue athenaeum#885: annotation-only. The `pii` import stays lazy at every
    # call site in this module (the existing convention here), so this never
    # pulls the module in at import time.
    from athenaeum.pii import ExcludedRecordIndex

log = logging.getLogger(__name__)


# Excluded-fields pin (issue athenaeum#2383): ONE reason string, shared by the
# three surfaces the pin covers — ``recall``'s withheld notice, the
# ``read_entity`` payload's ``sensitive_reads_withheld`` key, and
# ``enumerate_entities``' refusal — so a caller gets the same explanation
# whichever tool it asked.
#
# The string itself carries no value and no length: it is a flat statement
# with nothing in it to read off, which matters because it is handed to the
# remote caller the pin exists to keep values away from.
#
# What it claims is exactly what the pin delivers, and no more. A withheld
# read still REPORTS a field as withheld (`pii.RedactionMarker`, which names
# the field and how many values are on file but never a value) — deliberately,
# per that class's own docstring: "withheld" and "absent" must not collapse,
# or a caller reading "no email" cannot tell whether to route around the
# person. The pin does not narrow that marker, so a remote caller sees exactly
# what a caller that never asked for excluded values already sees today, and
# the wording here does not promise otherwise. `docs/design/security-posture.md`
# §2.1's remote-profile row states the residual disclosure explicitly.
#
# A literal here rather than a packaged template under ``src/athenaeum/prompts/``
# for the reason :mod:`athenaeum.recall_overflow` gives for ITS two lines: a
# template exists there because three independent callers (the MCP tool, the
# CLI and the sidecar) must render the same wording. This notice has one
# caller — the serve-time-pinned MCP server — and sits next to the
# ``[redacted - N value(s) on file]`` marker it stands in for, which is
# likewise a literal in this module.
SENSITIVE_READS_WITHHELD_REASON = (
    "this server was started with serve.sensitive_reads: off, so no sensitive "
    "value reaches any caller on this process; a withheld field is still "
    "reported as withheld, exactly as it is for a caller that did not ask "
    "for sensitive values (include_sensitive)"
)


#: What a page read can fail with: the file system, undecodable bytes, or a storage
#: refusal (a refusal reads as "could not read", exactly like a missing file).
_PAGE_READ_ERRORS = (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError)


def _read_page_text(path: Path) -> str:
    """The text of the file at *path*, as ``Path.read_text(encoding="utf-8")`` gave it.

    Raises :class:`FileNotFoundError` for a missing file. The directory holding the file
    is the view's root; a file or directory the corpus links to elsewhere (the auto-memory
    bridge) is allowed through, as the plain read followed it.
    """
    files = dir_view(path.parent, external_roots=[local.probe(path).resolved.parent]).files
    data = files.read(path.name)
    if data is None:
        raise FileNotFoundError(f"no such file: {path}")
    # Text-mode read: universal newlines.
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


#: What a text, or the lists and mappings that hold texts, is to the caller being answered.
#: ``None``: as it is stored.
ShownAs = Callable[[Any], Any] | None


def _read_page(path: Path, shown_as: ShownAs) -> tuple[dict[str, Any], str]:
    """The frontmatter and body of the page at *path* as the caller may see them."""
    page = parse_frontmatter(_read_page_text(path))
    return page if shown_as is None else (shown_as(page[0]), shown_as(page[1]))


# ---------------------------------------------------------------------------
# Recall helpers
# ---------------------------------------------------------------------------


def _snippet(body: str, tokens: list[str], max_chars: int = 400) -> str:
    """Extract a relevant snippet from body around the first token match."""
    body_lower = body.lower()
    best_pos = len(body)
    for token in tokens:
        pos = body_lower.find(token)
        if 0 <= pos < best_pos:
            best_pos = pos

    if best_pos >= len(body):
        return body[:max_chars].strip() + ("\u2026" if len(body) > max_chars else "")

    start = max(0, best_pos - 80)
    end = min(len(body), start + max_chars)
    prefix = "\u2026" if start > 0 else ""
    suffix = "\u2026" if end < len(body) else ""
    return prefix + body[start:end].strip() + suffix


# ---------------------------------------------------------------------------
# Public API (usable without FastMCP for testing)
# ---------------------------------------------------------------------------


_MAX_TOP_K = 50

# Issue athenaeum#1792: candidate-pool size BOTH sides of the vector-backend
# hybrid dispatch are re-queried at before fusion. Wider than `top_k` so a
# page either backend ranks just outside the final result size still gets a
# chance to surface via fusion -- the exact failure mode the issue's two
# reproduced cases hit. Widening only the fts5 side (measured first) was a
# no-op: reciprocal rank fusion sums `1/(k+rank)` across every list a hit
# is in, so with the vector side left at native `top_k`, at most `top_k`
# hits could ever be "present in both lists" and the fused top-k became
# exactly that intersection once that many overlapped -- no fts5-only hit
# could enter regardless of its fts5 rank. Both sides must widen together.
# `top_k` itself already bounds the floor for very small explicit `top_k`
# calls (`max(top_k, ...)` below).
_HYBRID_CANDIDATE_POOL = 15

def _render_recall_overflow_line(withheld_by_type: dict[str, int], *, at_least: bool) -> str:
    """Thin alias for :func:`athenaeum.recall_overflow.render_overflow_line`
    (issue athenaeum#1905). The behaviour is unchanged and is now shared with
    :func:`athenaeum.context.build_context`'s per-turn push path, which is
    where athenaeum#1894 measured the notice going missing."""
    return render_overflow_line(withheld_by_type, at_least=at_least)


def required_store(store: object, function: str) -> storage.StorageFacade:
    """*store* when it is a :class:`StorageFacade`; a path raises ``TypeError``.

    athenaeum#3919: the recall and entity-read entry points take the store, never the
    folder of its wiki or knowledge root.
    """
    if isinstance(store, StorageFacade):
        return store
    raise TypeError(
        f"{function}() takes a StorageFacade, not {type(store).__name__} "
        f"{store!r}: open the store with storage.facade_for(<knowledge root>) and "
        "pass it (athenaeum#3919)"
    )


#: The whole answer a remote caller gets for anything it may not do.
REMOTE_NOT_PERMITTED = "athenaeum: not-permitted"

def failure_detail(exc: BaseException) -> str:
    """``": <exc>"`` for a local caller, ``""`` for a remote one (athenaeum#4229)."""
    if REMOTE_CALL.get():
        log.error("a remote call failed: %s", exc, exc_info=exc)
        return ""
    return f": {exc}"


def read_refused_message(reason: str, *, local: bool) -> str:
    """What a caller refused the read of a whole store is told, instead of "no results".

    A caller on this machine (the command line, a local stdio server) is told
    the reason and what to do about it. A remote caller is told only
    ``not-permitted``: the same answer an unknown store gets, so the reply
    cannot be used to find out what exists.
    """
    if not local:
        return REMOTE_NOT_PERMITTED
    if reason == "audit-unwritable":
        hint = (
            "the access decision log cannot be written, and this read needs its "
            "row. Run `athenaeum access log verify`"
        )
    else:
        hint = (
            "the access: block of athenaeum.yaml does not let this caller read the "
            "store. Check its grants"
        )
    return f"athenaeum: the read was refused ({reason}): {hint}."


def recall_search(
    store: storage.StorageFacade,
    query: str,
    top_k: int = 5,
    *,
    location: str | None = None,
    search_backend: str = "keyword",
    cache_dir: Path | None = None,
    indexed_roots: Sequence[IndexedRoot] | None = None,
    config: dict[str, object] | None = None,
    with_pii: bool = False,
    usage_classes: Collection[str] | None = None,
    history: bool = False,
    type_filter: str | Sequence[str] | None = None,
    unprompted: bool = False,
    session_scope: str | None = None,
    tool_use_id: str | None = None,
    session_resolver: Any | None = None,
    vault_read_allowed: Callable[[str], bool] | None = None,
    contacts_pinned_off: bool = False,
    shown_as: ShownAs = None,
    private_notes: bool = True,
) -> str:
    """Search the knowledge wiki for pages relevant to *query*.

    Args:
        store: The store whose wiki is searched. A path is refused with
            ``TypeError`` (athenaeum#3919): open the store first
            (``storage.facade_for``).
        location: The surface of *store* whose wiki is searched; ``None`` is its
            default wiki.
        query: Search query string.
        top_k: Maximum results to return.
        search_backend: ``"keyword"`` (in-memory), ``"fts5"``, or ``"vector"``.
            All three dispatch through ``athenaeum.search.get_backend`` so
            results flow through one code path regardless of backend.
        cache_dir: Directory containing the search index (required for
            fts5/vector backends; ignored by keyword).
        indexed_roots: Additional intake roots that were fed into the index
            at build time (e.g. ``raw/auto-memory``). Used here to resolve
            hit filenames of the form ``<root_name>/<relpath>`` back to
            on-disk paths when rendering snippets.
        config: Resolved ``athenaeum.yaml`` config (issue athenaeum#532). Used to honor
            the storage-adapter ``recallable`` corpus policy: a hit whose entity
            class routes to a surface with ``recallable: false`` is dropped at
            the render layer (Layer C), re-checked against fresh frontmatter.
            ``None`` (default) skips the check —
            today's behavior — and is a no-op for the default configuration
            (every class maps to the all-true wiki surface).
        with_pii: Resolve each surviving hit's EXCLUDED fields and render them
            with the hit (issue athenaeum#885). Default ``False``, and the default
            path is byte-identical and free: with the flag unset, ZERO
            excluded-surface scans are performed and the output is exactly what
            it was before this parameter existed.

            This is strictly a RENDER-layer join, never a search-time
            predicate. It cannot widen the candidate set and cannot make an
            excluded page become a hit — excluded values are never indexed and
            are not searchable, only resolvable on a hit the corpus already
            produced. It is applied AFTER the athenaeum#532 ``recallable`` drop,
            so a hit that drop removes never triggers an excluded-surface
            lookup at all and the flag cannot be used to probe whether a
            record exists for a page the caller may not read.

            Authorization is deliberately unchanged: the rule is identical to
            :func:`entity_read`'s. Who may SET the flag remains the deferred athenaeum#864
            question; this parameter neither widens nor narrows it.
        usage_classes: Restrict resolved excluded values to these usage classes
            (issue athenaeum#866), threaded to the join exactly as
            :func:`athenaeum.pii.read_entity` accepts it. ``None`` (default)
            returns every value. Only meaningful with *with_pii* — the flag is
            not usage-class-blind, so a caller that must not receive a
            provider-sourced address (``docs/design/security-posture.md`` §2.3) can
            filter it here the same way ``read_entity``'s callers already can.
        history: Opt into a HISTORY query (issue athenaeum#904) — the caller is
            explicitly asking about the past, not the current state, so an
            expired ``daily``-bucket page must NOT be deprioritized relative
            to a fresher one (AC5). Default ``False`` applies AC4's
            currency-aware reorder to every result; ``True`` returns results
            in the backend's own relevance order, unchanged. Deliberately the
            most conservative opt-in mechanism (an explicit flag, not query-
            text inference) — see ``_recall_via_backend``'s docstring. Issue
            athenaeum#1493's supersession reorder shares this same gate: a
            superseded page is not demoted below its replacement in history
            mode either.
        type_filter: Issue athenaeum#964 — narrow the search to one or more entity
            classes (a page's ``type:``). ``None`` (default) searches every
            class, byte-identical to pre-athenaeum#964 behavior. An opaque,
            operator-defined string — NEVER validated against
            ``wiki/_schema/types.md`` here; see the ``entity_schema`` MCP
            tool / :mod:`athenaeum.entity_schema` for the declared/observed
            registry. A value this deployment has never seen returns an
            empty match together with the classes it DOES have, never a
            silent "no results" and never an error.
        unprompted: Issue athenaeum#718, re-scoped by athenaeum#1353 — opt into
            the UNPROMPTED push path: hits are packed, in the existing
            relevance order, within
            :func:`athenaeum.recall_settings.resolve_push_token_budget`'s token
            budget. Default ``False`` is today's behavior, byte-identical:
            every hit is returned in plain relevance order with no budget
            cap. ``True`` no longer restricts to a retrieval-cost tier or
            re-ranks by coordinate fit — issue athenaeum#1353 deleted that
            tier-weighted formula (``push_score`` / ``select_for_push``, in
            the since-deleted ``athenaeum.memory_tiers``): it had no
            production caller and duplicated the real spec, which lives in
            :func:`athenaeum.context._apply_budget`. The only remaining
            differences from ``False`` are the token-budget cap and the
            supersession exclusion described below. Intended for a
            non-interactive automation deciding what to surface into a
            turn on its own, not for an agent's own conversational tool
            call.

            Issue athenaeum#1493 (AC6): ``unprompted=True`` also EXCLUDES any hit
            carrying a declared ``superseded_by`` pointer, on top of the
            behavior above — a deliberately stricter policy than an explicit
            ``recall`` call, which demotes-and-marks a superseded hit rather
            than dropping it. An unprompted push has no caller turn to
            adjudicate a stale fact against, so it never volunteers one.
        session_scope: Issue athenaeum#718 — the calling session's scope
            coordinate (the same shape as a page's `claimed_scope`
            frontmatter value, issue athenaeum#714's ``scope`` dimension).
            When supplied, each hit's coordinate fit against this scope is
            computed (:func:`athenaeum.dimensions.scope_relation`) and
            reported in the recall hit header's ``**Scope:**`` segment
            only — it no longer weights push selection (issue athenaeum#1353
            deleted the coordinate-fit-weighted ranking that used to read
            this value for ``unprompted=True``). ``None`` (default) skips
            the header segment entirely.
        tool_use_id: issue athenaeum#1541 — the calling MCP request's
            ``claudecode/toolUseId`` (``_meta`` on the ``tools/call`` frame),
            used ONLY to attribute this call's push record to the session that
            actually made it. Purely instrumentation: it cannot affect which
            pages are returned or how they rank. ``None`` (every non-MCP
            caller) records against the environment id, stamped unresolved.
        session_resolver: issue athenaeum#1541 — the
            :class:`athenaeum.push_metrics.ToolUseSessionResolver` performing
            that join, held for the life of the connection so its scope /
            last-transcript caches survive across calls. ``None`` constructs a
            throwaway one, which is free on the ``tool_use_id=None`` path.

    Returns a formatted string of matching wiki pages with relevance scores
    and content snippets.
    """
    wiki_store = required_store(store, "recall_search")
    wiki_location = location
    wiki_path = wiki_store.directory("wiki", location=wiki_location)
    top_k = min(top_k, _MAX_TOP_K)

    if not local.probe(wiki_path).is_dir:
        where = "" if REMOTE_CALL.get() else f" at {wiki_path}"
        return f"Wiki directory not found{where}."

    # Issue athenaeum#907: a handle-shaped query (an address, or a registry
    # handle framed as a question) answers by exact reverse lookup rather than
    # similarity search. `resolve_handle_query` is a complete no-op \u2014 no
    # lookup of any kind \u2014 when the query is not handle-shaped, so an ordinary
    # query's output below is untouched by this branch existing.
    from athenaeum import identity_resolution, pii

    # athenaeum#3919: the store is the knowledge root for its default wiki and for
    # every surface; a surface's wiki is the same store read at that location.
    handle_resolution = identity_resolution.resolve_handle_query(
        wiki_store,
        wiki_store,
        query,
        location=wiki_location,
        config=config,
        with_pii=with_pii,
        usage_classes=usage_classes,
        cache_dir=cache_dir,
        vault_read_allowed=vault_read_allowed,
        contacts_pinned_off=contacts_pinned_off,
    )
    if handle_resolution is not None:
        # Issue athenaeum#1002: `contact_values[].source` can carry a raw
        # frontmatter/record value (including a bare YAML date) straight
        # through from `ContactClassification.source` — coerce it the same
        # way every other JSON-emitting read surface does.
        return json.dumps(
            handle_resolution.to_dict(),
            indent=2,
            sort_keys=True,
            default=pii.json_date_default,
        )

    if not tokenize_keyword_query(query):
        return "Query too short \u2014 provide at least one keyword (2+ characters)."

    return _recall_via_backend(
        wiki_store,
        query,
        top_k,
        search_backend,
        cache_dir,
        indexed_roots or [],
        config,
        location=wiki_location,
        with_pii=with_pii,
        usage_classes=usage_classes,
        history=history,
        type_filter=type_filter,
        unprompted=unprompted,
        session_scope=session_scope,
        tool_use_id=tool_use_id,
        session_resolver=session_resolver,
        vault_read_allowed=vault_read_allowed,
        shown_as=shown_as,
        private_notes=private_notes,
    )


def entity_read(
    store: storage.StorageFacade,
    uid: str,
    *,
    page_class: str,
    include_excluded: bool = False,
    usage_classes: Collection[str] | None = None,
    config: dict[str, Any] | None = None,
    not_found_label: str = "entity",
    cache_dir: Path | None = None,
    sensitive_reads: bool = True,
    vault_read_allowed: Callable[[str], bool] | None = None,
    contacts_pinned_off: bool = False,
    shown_as: ShownAs = None,
) -> str:
    """Read one entity's page by uid, with excluded-field inclusion gated by a flag.

    The MCP-facing wrapper around :func:`athenaeum.pii.read_entity` (issue
    athenaeum#886) and the generalization of :func:`person_read`, which is now a
    thin wrapper over this function with the class fixed to ``person``.

    It assembles excluded data only after the page is located by uid, and
    identically on this generic path and on the person path.

    Args:
        store: The knowledge store, or the path of its root (the parent of ``wiki/``).
        uid: The entity's durable uid.
        page_class: The wiki page ``type:`` (``person``, ``vendor``, …). It is
            mapped to the SURFACE class holding that entity's excluded record
            via :func:`athenaeum.storage.surface_class_for_page_class`, so callers
            of this interface speak in the class they can see on the page and
            never have to know the surface name. Note this argument selects the
            SURFACE, not the page: the page itself is resolved by uid through
            ``EntityIndex``, whatever its ``type:``.
        include_excluded: The sensitive-read flag (the tool's
            ``include_sensitive``). When ``True``, the actual values are
            included; default ``False`` withholds each behind a redaction
            marker. Who may set it remains the deferred athenaeum#864 question.
        usage_classes: Restrict returned values to these usage classes
            (issue athenaeum#866). ``None`` returns every value.
        config: Resolved ``athenaeum.yaml``, threaded through so the excluded
            surface resolves per the operator's ``storage.mapping``.
        not_found_label: The noun used in the not-found message, so
            :func:`person_read` keeps its exact existing wording
            (``person not found: uid=...``) while the generic tool says
            ``entity``. Presentation only — never a behavioural difference.
        cache_dir: The athenaeum cache dir (issue athenaeum#2181). Given, *uid* is
            located via :func:`athenaeum.entity_index_cache.entity_index_for_uid`
            — the filename fast path, then the persisted index, instead of a
            full :class:`~athenaeum.models.EntityIndex` scan. ``None`` (the
            default) keeps the full scan every pre-existing caller gets.
            Gating is unaffected either way.
        sensitive_reads: The serve-time sensitive-reads pin (issue
            athenaeum#2383), resolved by
            :func:`athenaeum.serve_settings.resolve_serve_sensitive_reads` and pinned
            onto the server process by :func:`create_server` -- never a tool
            argument, so a remote caller cannot pass ``True`` for itself.
            ``True`` (the default, and every pre-athenaeum#2383 caller) is
            unchanged behaviour. ``False`` forces *include_excluded* off HERE,
            at the argument :func:`athenaeum.pii.assemble_excluded_read` gates
            its value assembly on, so a withheld read never materialises an
            excluded value in this process at all -- rather than assembling
            one and editing it out of the rendered payload afterwards.
        shown_as: What a text is to a caller who may not read every withheld value;
            applied to the whole answer, after the values the caller may read are in it.

    Returns:
        A JSON string: the module's fail-closed refusal shape
        a ``{"ok": False, "error": ...}`` message for an unknown uid, or
        :meth:`athenaeum.pii.EntityRead.to_dict` -- plus, when
        *sensitive_reads* is ``False``, a ``sensitive_reads_withheld`` key
        naming the reason (:data:`SENSITIVE_READS_WITHHELD_REASON`) so a
        caller can tell the pin from an entity that simply has no record.
        With *include_excluded* set (and not withheld), a routed-value
        pointer in the page body is replaced by its value when the caller may
        read it (``store.vault.resolve``, the one place a pointer becomes a value).
    """
    knowledge_store = required_store(store, "entity_read")
    knowledge_path = knowledge_store.directory()
    store_config = config  # the config the store at this root is opened with
    from athenaeum import pii

    if not sensitive_reads:
        # Issue athenaeum#2383. Forced at the ASSEMBLY argument, before any
        # index or record is touched: `include_excluded` is what
        # `pii.assemble_excluded_read` branches on to put real values into
        # `EntityRead.contact`, so clearing it here means no excluded value is
        # ever read, held or rendered on this path. `usage_classes` goes with
        # it -- it only ever filters WITHIN that assembly, so keeping it would
        # be inert at best and a second place to get this wrong at worst.
        include_excluded = False
        usage_classes = None

    # athenaeum#2617: the page may live on any indexed surface, not only wiki/.
    # The same uid on two surfaces is refused by name rather than first-matched.
    # A class whose records are the pages needs every page under the uid: a
    # second one may carry the do-not-email mark.
    records_are_pages = not is_excluded(
        storage.surface_class_for_page_class(page_class, config), config
    )
    # Looked for only where this caller may read: a page anywhere else is not found, and
    # is no second page of the uid.
    every_surface = resolve_locator_surfaces(knowledge_path, config)
    refused = storage.refused_locations(knowledge_store, every_surface)
    try:
        entity_index = entity_index_for_uid(
            knowledge_store,
            uid,
            cache_dir=cache_dir,
            surfaces=[s for s in every_surface if s.prefix not in refused],
            wiki=storage.DEFAULT_ADAPTER_NAME not in refused,
            partial=bool(refused),
            reader=content_reader_for(knowledge_path, store_config),
            every_page=records_are_pages,
        )
    except AmbiguousPageUidError as exc:
        error = str(exc)
        if REMOTE_CALL.get():  # athenaeum#4229: the text names files on this disk
            log.error("a remote call failed: %s", exc)
            error = f"uid {uid!r} resolves to pages on more than one indexed surface"
        return json.dumps({"ok": False, "error": error}, indent=2)
    page_path = entity_index.get_by_uid(uid)
    if page_path is None:
        # athenaeum#1394: EntityIndex only scans `wiki_root`, so a `type:
        # person` page relocated by athenaeum#1247 is invisible to it even
        # though it still exists on disk. PersonRegistry is the sanctioned
        # index for wherever `person_registry.root` now points — it defaults
        # to `wiki_root` itself pre-relocation (see
        # `resolve_person_registry_root`), in which case this fallback never
        # fires and behavior on an unmigrated corpus is unchanged. Register
        # a hit directly on the index already built above so the SAME
        # instance, passed to `pii.read_entity` below, resolves it too —
        # rather than building a second index only this function would see.
        # athenaeum#4295: over the wiki folder itself the registry holds only pages the
        # index above has already looked among, and building it parses every page.
        # Anywhere else, only the files that changed are parsed.
        registry_root = resolve_person_registry_root(knowledge_path, config)
        wiki_pages = local.probe(entity_index.locator.wiki_root).resolved
        if local.probe(registry_root).resolved != wiki_pages:
            if cache_dir is not None:
                page_path = person_page_for_uid(dir_view(registry_root), uid, cache_dir)
            elif (entry := PersonRegistry(registry_root).get_by_uid(uid)) is not None:
                page_path = entry.path
        if page_path is not None:
            entity_index._by_uid[uid] = page_path
    # athenaeum#3174: a page of a type routed whole to a vault is in no index;
    # pii.read_entity finds it by uid in the vault itself.
    # Keyed on the vault page's own type, not on *page_class*'s surface class,
    # which can differ from the type (``person`` is on ``pii``).
    find_vault_record: pii.RecordFinder | None = None
    if cache_dir is not None:
        from athenaeum.contact_index_cache import record_for_uid

        find_vault_record = functools.partial(record_for_uid, cache_dir=cache_dir)
    _vault_page = (
        pii.vault_page_holder(knowledge_store, config, uid, find_record=find_vault_record)
        if page_path is None
        else None
    )
    not_found = json.dumps(
        {"ok": False, "error": f"{not_found_label} not found: uid={uid!r}"}, indent=2
    )
    # A remote caller who may not read the page is told what they are for any other uid,
    # with *include_excluded* and without; a local one that it is there and withheld.
    if (
        _vault_page is not None
        and REMOTE_CALL.get()
        and not (
            sensitive_reads
            and (
                _vault_page.by_rule  # looked up only for a caller who may read there
                if _vault_page.vault is None
                else knowledge_store.vault.may_read(_vault_page.vault)
            )
        )
    ):
        return not_found
    _vault_read = _vault_page is not None
    if page_path is None and not _vault_read:
        wiki_folder = knowledge_path / "wiki"
        if not local.probe(wiki_folder).is_dir:
            where = "" if REMOTE_CALL.get() else f" at {wiki_folder}"
            error = f"Wiki directory not found{where}."
            return json.dumps({"ok": False, "error": error}, indent=2)
        return not_found

    surface_class = storage.surface_class_for_page_class(page_class, config)
    if include_excluded and sensitive_reads and vault_read_allowed is not None:
        # athenaeum#3176: a served process asks, per vault, whether this
        # request's principal holds read, BEFORE the include path is taken. A
        # refusal is exactly the serve-time pin: the same read, the same
        # markers and the same withheld key.
        if _vault_page is not None:
            vault = _vault_page.vault
            permitted = vault is None or vault_read_allowed(vault)
        else:
            permitted = surface_read_permitted(vault_read_allowed, surface_class, config)
        if not permitted:
            sensitive_reads = False
            include_excluded = False
            usage_classes = None

    # The record is looked up in the persisted index, which re-reads only the records
    # that changed, rather than by reading the whole surface for every request. A
    # surface that is not excluded is the wiki itself and is never indexed.
    excluded_index = None
    from athenaeum.identity_resolution import contact_details_readable

    # athenaeum#4229: decided before any record is looked up.
    # A page a privacy rule moved to a vault keeps its contact record's own rule
    # (athenaeum#4486).
    contacts_withheld = (
        _vault_page is None or _vault_page.by_rule
    ) and not contact_details_readable(
        knowledge_store,
        config,
        surface_class,
        vault_read_allowed,
        pinned_off=contacts_pinned_off,
    )
    if not contacts_withheld and cache_dir is not None and is_excluded(surface_class, config):
        from athenaeum.identity_resolution import prepare_excluded_index

        excluded_index = prepare_excluded_index(
            knowledge_store,
            config=config,
            cache_dir=cache_dir,
            surface_class=surface_class,
            uid_only=True,
        )

    try:
        result = pii.read_entity(
            knowledge_store,
            config,
            uid,
            reader=content_reader_for(knowledge_path, store_config),
            surface_class=surface_class,
            excluded_index=excluded_index,
            include_excluded=include_excluded,
            usage_classes=usage_classes,
            entity_index=entity_index,
            contacts_withheld=contacts_withheld,
            find_vault_record=find_vault_record,
        )
    except storage.AccessDenied:
        if _vault_page is None or not REMOTE_CALL.get():
            raise
        result = None
    if result is None:
        return not_found
    # Issue athenaeum#1002: `result.to_dict()["frontmatter"]` is the page's
    # RAW parsed frontmatter, which can carry a `datetime.date`/`datetime`
    # value straight from a bare YAML date — coerce it to ISO-8601 rather
    # than letting `json.dumps` raise on it.
    payload = result.to_dict()
    if contacts_withheld:
        payload["contact_details_withheld"] = True
    if not sensitive_reads:
        # Issue athenaeum#2383: say the pin acted. Without this, a withheld
        # read is indistinguishable from an entity with no excluded record,
        # and a caller retries the same call forever. The reason string names
        # no value and no count -- see SENSITIVE_READS_WITHHELD_REASON.
        payload["sensitive_reads_withheld"] = SENSITIVE_READS_WITHHELD_REASON
    elif include_excluded and isinstance(payload.get("body"), str):
        # athenaeum#3163: the same flag resolves routed-value pointers in the
        # body, under the class's own read_policy.
        # athenaeum#3524: the one seam. The store's own decision (policy, vault grant, audit) is
        # applied to every pointer.
        # The reader asks for the page unredacted; the store reinserts what the caller may read.
        opened = facade_for(knowledge_path, store_config)
        payload["body"] = opened.vault.read_page(
            payload["body"], unredacted=True
        )
        payload["frontmatter"] = opened.vault.read_fields(payload.get("frontmatter"))
    if shown_as is not None:
        payload = shown_as(payload)
    return json.dumps(payload, indent=2, default=pii.json_date_default)


#: Prefix federated off-corpus hits are tagged with before being merged into
#: a corpus hit list (issue athenaeum#984 AC1). A fixed literal, not the
#: off-corpus root's on-disk ``.name`` — the extra-roots convention
#: ``resolve_hit_path`` otherwise uses matches by directory name, which an
#: operator's off-corpus ``surface_root`` has no reason to share.
_OFF_CORPUS_HIT_PREFIX = "off-corpus/"


def resolve_hit_path(
    filename: str,
    store: storage.StorageFacade,
    indexed_roots: Sequence[IndexedRoot],
    *,
    location: str | None = None,
    off_corpus_root: Path | None = None,
) -> tuple[Path | None, str]:
    """Resolve an indexed filename back to an on-disk path + display label.

    Indexed filenames come in three shapes:

    - Wiki entries: bare name (``lean-startup.md``). Resolved against
      *store*'s wiki (the one at *location*) with the ``wiki/`` display prefix.
    - Extra-root entries: ``<root_name>/<relpath>``. The first path
      segment is matched against an indexed surface's prefix (a configured
      surface's name, or a bare extra root's folder name) and the
      remainder resolved against that root. Display prefix is
      ``<root_name>/`` so the path a human sees matches the indexed
      filename.
    - Off-corpus entries (issue athenaeum#984): ``off-corpus/<relpath>`` —
      the fixed :data:`_OFF_CORPUS_HIT_PREFIX`, applied only to hits
      federated in from :func:`athenaeum.off_corpus.query_off_corpus`
      (see ``_recall_via_backend``). Resolved against *off_corpus_root*
      when supplied; never confused with an extra root's ``.name`` match.

    Returns ``(path, display_prefix)``. ``path`` is ``None`` when the
    file cannot be located (stale index, renamed directory, or an
    off-corpus hit resolved with no *off_corpus_root* supplied); callers
    should render the hit with an empty body rather than crash.
    """
    if off_corpus_root is not None and filename.startswith(_OFF_CORPUS_HIT_PREFIX):
        rel = filename[len(_OFF_CORPUS_HIT_PREFIX) :]
        return off_corpus_root / rel, filename

    if "/" not in filename:
        # Wiki entry: flat, shallow.
        return store.directory("wiki", location=location) / filename, f"wiki/{filename}"

    root_name, _, rel = filename.partition("/")
    for item in indexed_roots:
        surface = as_indexed_surface(item)
        if surface.prefix == root_name:
            return surface.root / rel, filename
    # Unknown root (index built against a different config, or an
    # off-corpus hit with no off_corpus_root supplied). Return the indexed
    # filename verbatim so callers still see what matched rather than a
    # silent empty render.
    return None, filename


def hit_frontmatter(
    filename: str,
    *,
    store: storage.StorageFacade,
    indexed_roots: Sequence[IndexedRoot],
    location: str | None = None,
    shown_as: ShownAs = None,
    config: dict[str, Any] | None = None,
) -> dict[str, object] | None:
    """The frontmatter of one hit's page, or ``None`` when it cannot be read."""
    path, label = resolve_hit_path(filename, store, indexed_roots, location=location)
    shown_as = _view_of(label, shown_as, indexed_roots, config)
    if path is None:
        return None
    try:
        return _read_page(path, shown_as)[0]
    except _PAGE_READ_ERRORS:
        return None


def _readable_hits(
    store: storage.StorageFacade,
    indexed_roots: Sequence[IndexedRoot],
    refused: frozenset[str],
    *,
    location: str | None = None,
) -> Callable[[tuple[str, str, float]], bool]:
    """Whether a hit's page is in none of the *refused* locations.

    A hit whose page cannot be placed is not: it could be a page of one of them.
    """
    wiki = location or storage.DEFAULT_ADAPTER_NAME
    prefixes = {
        surface.prefix: wiki if surface.intake else surface.prefix
        for surface in map(as_indexed_surface, indexed_roots)
    }

    def readable(hit: tuple[str, str, float]) -> bool:
        name, _, rest = hit[0].partition("/")
        place = prefixes.get(name) if rest else wiki
        return place is not None and place not in refused

    return readable


def _both_show(
    readable: Callable[[tuple[str, str, float]], bool] | None,
    shown: Callable[[str], bool],
    hit: tuple[str, str, float],
) -> bool:
    return (readable is None or readable(hit)) and shown(hit[0])


def _may_show_page(readable: Callable[[tuple[str, str, float]], bool], name: str) -> bool:
    return readable((name, "", 0.0))


def _fill_window(
    search: Callable[[int], list[tuple[str, str, float]]],
    window: int,
    readable: Callable[[tuple[str, str, float]], bool] | None,
) -> list[tuple[str, str, float]]:
    """The first *window* hits of *search* that are *readable* (``None``: every one is).

    Asks for more until it has them or the index has no more, so that a page the caller
    may not read neither takes the place of one they may nor is counted to them.
    """
    asked = window
    hits = search(asked)
    if readable is None:
        return hits
    while True:
        kept = [hit for hit in hits if readable(hit)]
        if len(kept) >= window or len(hits) < asked:
            return kept[:window]
        asked *= 4
        hits = search(asked)


def drop_vanished_hits(
    hits: list[tuple[str, str, float]],
    store: storage.StorageFacade,
    indexed_roots: Sequence[IndexedRoot],
    *,
    location: str | None = None,
    off_corpus_root: Path | None = None,
) -> list[tuple[str, str, float]]:
    """Drop hits whose indexed file no longer exists on disk (athenaeum#3090).

    An index can lag the corpus: ``run`` compiles a raw note and deletes it,
    and until the index is refreshed a hit for the deleted file would render
    as an empty ``[uncompiled]`` ghost. One ``is_file`` stat per hit. A hit
    whose filename cannot be resolved to a path at all (unknown root) is kept,
    exactly as before. Shared by the MCP ``recall`` tool and ``athenaeum recall``.
    """
    kept: list[tuple[str, str, float]] = []
    for hit in hits:
        path, _ = resolve_hit_path(
            hit[0], store, indexed_roots, location=location, off_corpus_root=off_corpus_root
        )
        if path is not None and not local.probe(path).is_file:
            continue
        kept.append(hit)
    return kept


# Matches the FIRST ISO-8601 date (YYYY-MM-DD) embedded anywhere in a value.
# ``source_ref`` values are colon-delimited (``api:apollo:2026-05-09``) and
# ``created``/``updated`` may be a full timestamp (``2026-06-30T12:00:00``);
# both cases carry the date as a leading substring of one segment.
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _date_part(value: object) -> str:
    """Return the first ``YYYY-MM-DD`` date found in ``value``, or ``""``.

    Accepts a ``str`` (possibly a colon-delimited ``source_ref`` or an ISO
    timestamp) or a ``date``/``datetime`` (whose ``isoformat`` starts with the
    date). Anything without a recognizable date yields ``""`` so the caller can
    omit the parenthetical rather than render a bare/garbage token.
    """
    if value in (None, ""):
        return ""
    match = _ISO_DATE_RE.search(str(value))
    return match.group(0) if match else ""


# Same wikilink grammar as ``inference_blocks._WIKILINK_RE`` /
# ``resolutions._WIKILINK_RE`` (Obsidian-style ``[[slug]]`` / ``[[slug|alias]]``).
# Kept as a separate, local pattern object rather than importing a private
# name from another module — matches those modules' own stated rationale for
# not sharing the compiled regex object across modules.
_WIKILINK_RE = re.compile(r"\[\[([^\[\]|\n]+?)(?:\|[^\[\]\n]*)?\]\]")


def _extract_outbound_links(body: str) -> list[str]:
    """Return the wikilink targets in a page body, order-preserved, deduped.

    Issue athenaeum#964: the outbound half of "return related records so an agent
    can continue digging" — the cheap, deterministic half the issue scopes in
    (inbound backlinks need a new index and are out of scope). Slug only (the
    ``|alias`` half of ``[[slug|alias]]`` is display text, not a target).
    """
    slugs: list[str] = []
    seen: set[str] = set()
    for m in _WIKILINK_RE.finditer(body):
        raw = m.group(1).strip()
        if not raw or raw in seen:
            continue
        seen.add(raw)
        slugs.append(raw)
    return slugs


class _LinkNameIndex:
    """Lazy ``uid -> display name`` resolver for a recall call's outbound links.

    Issue athenaeum#1845: a bare uid on a hit's ``**Links:**`` line gives a
    reader nothing to judge relevance by, so a page that plausibly answers
    the unanswered half of a question reads exactly like one that does not.
    Rendering ``<uid> \u2014 <name>`` costs one short name per link and makes
    the edge judgeable.

    ONE instance per ``recall`` call, shared across every hit and built only
    on first use -- the same "one index for the WHOLE call, loaded lazily on
    its first lookup" shape the issue athenaeum#885 excluded-record indexes
    already use in this render loop. A call whose hits carry no
    ``[[wikilink]]`` at all never touches the filesystem here.

    Resolution is scoped to the wiki folder, the same root a follow-up
    ``read_entity`` resolves a uid against
    (:class:`athenaeum.models.EntityIndex`), so the name shown on the link is
    the name the follow-up read lands on. Anything this cannot resolve -- a
    dangling link, a target outside the wiki root, a page carrying no
    ``name:`` -- yields ``None``, and the caller renders the bare uid exactly
    as it did before this existed. Never an empty dash, never a dropped link.
    """

    def __init__(
        self,
        store: storage.StorageFacade,
        surfaces: Sequence[Any] = (),
        *,
        location: str | None = None,
        shown_as: ShownAs = None,
    ) -> None:
        self._shown_as = shown_as
        self._wiki_root = store.directory("wiki", location=location)
        self._surfaces = tuple(surfaces)
        self._stems: dict[str, Path] | None = None
        self._names: dict[str, str | None] = {}
        #: Full-frontmatter memo (issue athenaeum#2538), keyed and resolved the
        #: SAME lazy way :meth:`name_for` always has -- :meth:`meta_for` is
        #: what the Parent/Sub-pages relation lines use (they need the
        #: target's `type` for the policy filter, not
        #: just its `name`), and :meth:`name_for` is now a thin projection of
        #: it so a uid both call sites touch is read from disk once, not
        #: twice.
        self._metas: dict[str, dict[str, object] | None] = {}

    def _stem_paths(self) -> dict[str, Path]:
        """``{filename stem: path}`` for the wiki root, listed ONCE per call.

        Filenames are LISTED here, never read: the per-page frontmatter read
        happens in :meth:`name_for`, only for the handful of targets a
        rendered hit actually links to.
        """
        if self._stems is None:
            try:
                found = dir_view(self._wiki_root).files.list("", recursive=False, pattern="*.md")
                paths = sorted(self._wiki_root / meta.key.name for meta in found)
            except (OSError, local.LocalRefusal, BackendKeyError):
                paths = []
            stems: dict[str, Path] = {}
            for path in paths:
                stems.setdefault(path.stem, path)
            # athenaeum#2617: a link target may live on an indexed surface; the
            # wiki wins a stem clash, and the page's own uid settles the rest.
            for _key, path in PageLocator(self._wiki_root, self._surfaces).iter_surface_pages():
                stems.setdefault(path.stem, path)
            self._stems = stems
        return self._stems

    def _candidates(self, uid: str) -> list[Path]:
        """Pages whose filename could be *uid*'s, cheapest shape first."""
        stems = self._stem_paths()
        exact = stems.get(uid)
        if exact is not None:
            return [exact]
        # A wiki page is written as ``<uid>-<slug>.md``
        # (:meth:`athenaeum.models.WikiEntity.filename`), so a uid target
        # matches by prefix there. The eval corpora write a flat
        # ``<uid>.md``, which the exact hit above already covers.
        prefix = f"{uid}-"
        return [path for stem, path in stems.items() if stem.startswith(prefix)]

    def meta_for(self, uid: str) -> dict[str, object] | None:
        """The target page's full frontmatter dict, or ``None`` if unresolved.

        Memoized per uid for the life of the call, including the negative
        result -- a corpus where the same dangling link/relation target
        appears on several hits pays for one lookup, not one per hit (issue
        athenaeum#2538: the SAME laziness :meth:`name_for` has always had).
        """
        if uid in self._metas:
            return self._metas[uid]
        resolved: dict[str, object] | None = None
        for path in self._candidates(uid):
            try:
                meta, _ = _read_page(path, self._shown_as)
            except _PAGE_READ_ERRORS:
                continue
            # A ``<uid>-<slug>.md`` PREFIX match is only a candidate: uid
            # ``person-dara`` prefixes ``person-dara-holt.md`` too. The
            # page's own frontmatter uid is what settles it. An exact
            # filename-stem hit IS the target by construction, so it is
            # accepted whatever its frontmatter says.
            if path.stem != uid and str(meta.get("uid") or "") != uid:
                continue
            resolved = meta
            break
        self._metas[uid] = resolved
        return resolved

    def name_for(self, uid: str) -> str | None:
        """The target page's frontmatter ``name:``, or ``None`` if unresolved.

        A thin projection of :meth:`meta_for` -- memoized there, so this
        adds no second read for a uid :meth:`meta_for` already resolved.
        """
        if uid in self._names:
            return self._names[uid]
        meta = self.meta_for(uid)
        resolved: str | None = None
        if meta is not None:
            name = meta.get("name")
            if isinstance(name, str) and name.strip():
                resolved = name.strip()
        self._names[uid] = resolved
        return resolved


def _render_outbound_links(uids: list[str], names: "_LinkNameIndex") -> str:
    """Render a hit's ``**Links:**`` line, or ``""`` when it has none.

    Issue athenaeum#1845. Selection and ordering of the targets are
    :func:`_extract_outbound_links`'s, untouched here: this function only
    decides how each already-selected target is spelled.
    """
    if not uids:
        return ""
    rendered: list[str] = []
    for uid in uids:
        name = names.name_for(uid)
        rendered.append(f"{uid} \u2014 {name}" if name else uid)
    return f"**Links:** {', '.join(rendered)}\n"


def _relation_target_visible(
    meta: dict[str, object] | None,
    *,
    enforce_recallable: bool,
    config: dict[str, object] | None,
) -> bool:
    """True iff a relation target (a hit's parent, or one of its children)
    passes the SAME policy filter the hit itself passed
    through (issue athenaeum#2538 AC3) -- an unresolved target (``None``)
    is never visible. Deliberately the check the main hit loop
    in :func:`_recall_via_backend` applies, so a sub-page
    the caller may not see is neither named nor counted: this predicate is
    called BEFORE the Sub-pages line's remainder count is computed, never
    after, which is what keeps the count from leaking a restricted page's
    existence.
    """
    if meta is None:
        return False
    if enforce_recallable:
        page_type = str(meta.get("type") or "")
        if not is_recallable(page_type, config):
            return False
    return True


def _render_relation_lines(
    fm: dict[str, object],
    *,
    names: "_LinkNameIndex",
    enforce_recallable: bool,
    config: dict[str, object] | None,
    sub_pages_cap: int,
) -> tuple[str, set[str]]:
    """Render a hit's ``**Parent:**``/``**Sub-pages:**`` lines (issue
    athenaeum#2538 AC1/AC2), and the set of uids they named -- so the caller
    can drop those same uids from the ``**Links:**`` line (AC4).

    Reads the relation ONLY through :func:`athenaeum.page_relations.read_relations`,
    applied to *fm* -- the hit's OWN already-in-memory frontmatter, so a hit
    with no ``parent:`` key and no ``related`` child rows returns immediately
    with zero extra file reads (AC6: matching :class:`_LinkNameIndex`'s own
    laziness -- a call whose hits carry no relation never touches *names* at
    all). A hit that DOES carry a relation resolves each target via
    *names* (:meth:`_LinkNameIndex.meta_for`), the SAME per-call lazy index
    the ``**Links:**`` line already uses and already memoizes, then applies
    :func:`_relation_target_visible` -- the hit's own policy filter
    -- before the target is named OR counted (AC3).

    Ranking and the hit set are untouched -- this function only renders two
    additional lines next to an already-selected, already-ordered hit (AC5).
    """
    rel = read_relations(fm)
    if rel.parent is None and not rel.children:
        return "", set()

    rendered_uids: set[str] = set()
    lines: list[str] = []

    if rel.parent is not None:
        parent_meta = names.meta_for(rel.parent.uid)
        if _relation_target_visible(
            parent_meta,
            enforce_recallable=enforce_recallable,
            config=config,
        ):
            assert parent_meta is not None  # narrowed by _relation_target_visible
            parent_name = str(parent_meta.get("name") or rel.parent.uid)
            lines.append(f"**Parent:** {rel.parent.uid} \u2014 {parent_name}\n")
            rendered_uids.add(rel.parent.uid)

    if rel.children:
        visible_children: list[tuple[str, str]] = []
        for child in rel.children:
            child_meta = names.meta_for(child.uid)
            if _relation_target_visible(
                child_meta,
                enforce_recallable=enforce_recallable,
                config=config,
            ):
                assert child_meta is not None  # narrowed by _relation_target_visible
                child_name = str(child_meta.get("name") or child.uid)
                visible_children.append((child.uid, child_name))
        if visible_children:
            # The cap -- and therefore the remainder count -- is applied
            # AFTER visibility filtering (AC3): a restricted caller whose
            # one visible child is also within the cap sees that one name
            # and a remainder of 0 (no "+N more" suffix at all), never a
            # count that includes the sub-page it was just denied.
            shown = visible_children[:sub_pages_cap]
            remainder = len(visible_children) - len(shown)
            rendered = ", ".join(f"{uid} \u2014 {name}" for uid, name in shown)
            suffix = f" (+{remainder} more)" if remainder > 0 else ""
            lines.append(f"**Sub-pages:** {rendered}{suffix}\n")
            rendered_uids.update(uid for uid, _name in shown)

    return "".join(lines), rendered_uids


def _cited_marker_labels(snippet: str) -> list[str]:
    """Footnote labels the *snippet* cites, order-preserved, deduped (athenaeum#1730).

    A recall hit renders an EXCERPT, so the markers it actually carries are a
    subset of the page's. This is the selector that keeps the hit's resolved
    ``**Footnotes:**`` block to the sources the reader can actually see a
    marker for.
    """
    labels: list[str] = []
    seen: set[str] = set()
    for m in INLINE_MARKER_RE.finditer(snippet):
        label = m.group(1)
        if label in seen:
            continue
        seen.add(label)
        labels.append(label)
    return labels


def _recall_metadata_lines(fm: dict[str, object]) -> list[str]:
    """Build the compact provenance/context header for one recall hit (athenaeum#325).

    Returns 0-2 markdown lines inserted between the ``**Tags:**`` line and the
    snippet so a consuming agent can judge trust/currency WITHOUT opening the
    page:

    - Line 1 (``·``-joined): ``**Source:**`` (``source_type`` + the date part
      of ``source_ref``/``created``), ``**Updated:**`` (from ``updated``), and
      ``**Valid:**`` (``<from> → <until>``, ``open`` for a missing bound). Each
      segment is OMITTED at its default — a ``source_type`` of ``inferred`` (or
      absent), an empty ``updated``, and an absent validity window each render
      nothing, so an uncontested/unscoped page adds at most this one line.
    - Line 2 (only when set): ``**Status:**`` pointing at the pending-question
      queue when the page is contradiction-flagged. This is the load-bearing
      case — silently returning one side of a disputed pair is the failure
      this header prevents.
    - Line 3 (only when set, issue athenaeum#1493 AC2): a SECOND ``**Status:**``
      line naming what a declared ``superseded_by`` pointer names as the
      replacement, when the hit carries one. Distinct from the contradiction
      line above (a page can be both, or either, independently) — this is
      what lets the agent adjudicate a hit :func:`_reorder_hits_by_supersession`
      demoted but did not exclude, rather than reading a stale fact with the
      same authority as its replacement.

    When none of source/updated/valid/status apply the list is empty and the
    caller renders exactly the pre-athenaeum#325 output (no blank metadata line).
    """
    segments: list[str] = []

    # Source: only for a non-default, in-vocabulary origin. ``inferred`` (the
    # honest fallback) and absent/typo'd values are treated as default → omit.
    source_type = fm.get("source_type")
    if (
        isinstance(source_type, str)
        and source_type in SOURCE_TYPES
        and source_type != DEFAULT_SOURCE_TYPE
    ):
        date = _date_part(fm.get("source_ref")) or _date_part(fm.get("created"))
        segments.append(
            f"**Source:** {source_type} ({date})"
            if date
            else f"**Source:** {source_type}"
        )

    updated = _date_part(fm.get("updated"))
    if updated:
        segments.append(f"**Updated:** {updated}")

    # Valid: only when the page actually carries a validity window. Reuse the
    # shared bound renderer so the header agrees with the temporal predicates.
    if fm.get("valid_from") or fm.get("valid_until"):
        vfrom = validity_bound_str(fm, "valid_from") or "open"
        vuntil = validity_bound_str(fm, "valid_until") or "open"
        segments.append(f"**Valid:** {vfrom} → {vuntil}")

    lines: list[str] = []
    if segments:
        lines.append(" · ".join(segments))

    status = fm.get("status")
    contested = (isinstance(status, str) and status == "contradiction-flagged") or bool(
        fm.get("contradictions_detected")
    )
    if contested:
        lines.append("**Status:** contradiction-flagged (see _pending_questions.md)")

    # Issue athenaeum#1493 AC2: mark a declared supersession so the agent can
    # adjudicate two conflicting hits instead of receiving them with equal,
    # undistinguished authority. Shows the NEXT hop only (the value the
    # page's own frontmatter names) — never resolved transitively — which is
    # what keeps this a plain per-hit read with no chain-walk to hang on.
    superseded_by = parse_superseded_by(fm)
    if superseded_by:
        lines.append(f"**Status:** superseded — see {superseded_by!r}")

    return lines


def _is_deprioritized_for_currency(
    fm: dict[str, object], *, as_of: date | None = None
) -> bool:
    """True when *fm* is an EXPIRED daily-bucket page (issue athenaeum#904, AC4).

    Deliberately narrow, per the design brief: only ``bucket: daily`` pages
    are ever deprioritized. ``weekly``/``durable``/unbucketed pages are never
    touched by this predicate — a corpus with no ``bucket:`` anywhere is
    completely unaffected, which is the load-bearing compatibility
    constraint. Reuses the EXISTING athenaeum#308 :func:`valid_until_expired`
    predicate rather than inventing a parallel validity concept — "expired"
    here means exactly what it means everywhere else in this codebase.
    """
    if parse_bucket(fm) != "daily":
        return False
    return valid_until_expired(fm, as_of)


def _reorder_hits_by_currency(
    hits: list[tuple[str, str, float]],
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    indexed_roots: Sequence[IndexedRoot],
    off_corpus_root: Path | None = None,
) -> list[tuple[str, str, float]]:
    """Stable-partition *hits* so an expired daily-bucket page sorts after
    every other hit, without changing the relative order within either group
    (issue athenaeum#904, AC4/AC5).

    **Deprioritizes, does not filter.** This only REORDERS the hits the
    backend already selected as the top *n* by relevance — it never widens
    the candidate pool beyond what the caller asked for and never drops a
    hit. An expired daily page that would have appeared in the results still
    appears; it is simply no longer guaranteed to rank above a page that is
    not currency-penalized. Every :class:`SearchBackend` guarantees its
    return is "ordered by relevance, best first" regardless of the backend's
    own score scale/direction (BM25 vs cosine distance vs the keyword
    backend's integer score) — reordering by stable partition, rather than
    by rewriting the numeric ``score``, works identically across all three
    without needing to know or preserve any backend's score semantics.

    Called only when the caller did NOT opt into history mode (see
    ``_recall_via_backend``'s ``history`` parameter) — with no bucket data in
    the corpus at all, every hit is "not deprioritized" and this is a no-op,
    preserving today's order exactly.
    """
    primary: list[tuple[str, str, float]] = []
    deprioritized: list[tuple[str, str, float]] = []
    for hit in hits:
        filename = hit[0]
        page_path, _ = resolve_hit_path(
            filename, store, indexed_roots, location=location, off_corpus_root=off_corpus_root
        )
        fm: dict[str, object] = {}
        if page_path is not None and local.probe(page_path).is_file:
            try:
                text = _read_page_text(page_path)
                fm, _ = parse_frontmatter(text)
            except _PAGE_READ_ERRORS:
                fm = {}
        if _is_deprioritized_for_currency(fm):
            deprioritized.append(hit)
        else:
            primary.append(hit)
    return primary + deprioritized


def _is_superseded(fm: dict[str, object]) -> bool:
    """True when *fm* declares a non-empty ``superseded_by`` pointer (issue athenaeum#1493).

    Deliberately a ONE-HOP, purely local check: it reads only the hit's own
    frontmatter and never follows the pointer to see whether the replacement
    is itself superseded (a longer chain), and never checks for a cycle. That
    is what makes chain length and cycles a non-issue here rather than
    something handled defensively — every page in an N-hop chain marks/
    demotes off its OWN field independently, so there is nothing to traverse
    and therefore nothing to hang on. (A mutual ``supersedes``/
    ``superseded_by`` pair is also already rejected as a declared
    contradiction at merge time — ``merge.py``'s MUST #3 — so an intake-clean
    corpus cannot even produce the cycle case; this function does not rely on
    that guarantee to stay safe.)
    """
    return bool(parse_superseded_by(fm))


def _reorder_hits_by_supersession(
    hits: list[tuple[str, str, float]],
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    indexed_roots: Sequence[IndexedRoot],
    off_corpus_root: Path | None = None,
) -> list[tuple[str, str, float]]:
    """Stable-partition *hits* so a declared-superseded page sorts after every
    other hit, without changing relative order within either group (issue
    athenaeum#1493, AC1/AC4).

    Same technique, and same "deprioritizes, does not filter" contract, as
    :func:`_reorder_hits_by_currency` (issue athenaeum#904) just above — see
    that function's docstring for why a stable partition over the backend's
    own top-*n* works identically across FTS5/vector/keyword without needing
    any backend's score semantics. A superseded page that would have
    appeared still appears (AC2 needs it present to mark); it is simply no
    longer guaranteed to rank above its replacement.

    **Index-vs-render-time (AC1):** this reads FRESH on-disk frontmatter per
    hit, exactly like the currency reorder and the Layer-C re-checks below —
    it is NOT carried as a column in the FTS5/vector index. Two reasons: (1)
    neither indexed backend's ``query()`` return shape carries frontmatter,
    so demoting to a plain ``(filename, name, score)`` slot cannot be done
    without either enlarging the shared ``SearchBackend`` Protocol return
    (a cross-cutting change well beyond this issue) or re-reading the page —
    and reading the page is exactly what render already does one line below
    this call, so a second read here is one extra cheap stat+read against a
    result set bounded by ``top_k``, not a new I/O shape; (2) it keeps the
    change purely ADDITIVE to ``search.py`` (only ``_is_recall_inactive``
    changed there, to stop hard-excluding a superseded page — see its
    docstring) rather than bumping the FTS5 schema version / vector metadata
    schema version, both of which force a full reindex on next build.

    Called unconditionally alongside :func:`_reorder_hits_by_currency` at
    their shared call site (skipped together under ``history=True`` — an
    explicit "I am asking about the past" query gets no currency-style
    demotion of any kind, matching the reasoning ``history`` already applies
    to the daily-bucket case).
    """
    current: list[tuple[str, str, float]] = []
    superseded: list[tuple[str, str, float]] = []
    for hit in hits:
        filename = hit[0]
        page_path, _ = resolve_hit_path(
            filename, store, indexed_roots, location=location, off_corpus_root=off_corpus_root
        )
        fm: dict[str, object] = {}
        if page_path is not None and local.probe(page_path).is_file:
            try:
                text = _read_page_text(page_path)
                fm, _ = parse_frontmatter(text)
            except _PAGE_READ_ERRORS:
                fm = {}
        if _is_superseded(fm):
            superseded.append(hit)
        else:
            current.append(hit)
    return current + superseded


def is_uncompiled_display_prefix(
    display_prefix: str, indexed_roots: Sequence[IndexedRoot] = ()
) -> bool:
    """True when *display_prefix* names a raw-intake (pre-compile) hit.

    Issue athenaeum#2313 (AC5): a hit resolved from one of
    ``recall.extra_intake_roots`` (today ``raw/auto-memory``,
    ``raw/claude-session`` and ``raw/remote-session``) has not been through
    the librarian at all —
    unlike a compiled ``wiki/`` page, or an off-corpus hit (issue athenaeum#984),
    which is federated from a DIFFERENT corpus, not raw intake. Decided purely
    from :func:`resolve_hit_path`'s ``display_prefix`` string, which already
    disambiguates all three shapes — no frontmatter read needed.

    Issue athenaeum#2621: a hit from a configured storage SURFACE (an
    :class:`~athenaeum.storage.IndexedSurface` with ``intake=False``, e.g. a
    read-only mount of a shared recipe repository) holds compiled pages, so it
    is not uncompiled; pass *indexed_roots* so the prefix can be matched.
    """
    if display_prefix.startswith("wiki/") or display_prefix.startswith(_OFF_CORPUS_HIT_PREFIX):
        return False
    for item in indexed_roots:
        surface = as_indexed_surface(item)
        if not surface.intake and display_prefix.startswith(f"{surface.prefix}/"):
            return False
    return True


def _view_of(
    display_prefix: str,
    shown_as: ShownAs,
    indexed_roots: Sequence[IndexedRoot],
    config: dict[str, Any] | None,
) -> ShownAs:
    """*shown_as* for the hit *display_prefix*: a note not compiled yet can hold values nobody
    has decided about (:func:`athenaeum.shown_text.uncompiled_view`)."""
    if shown_as is None or not is_uncompiled_display_prefix(display_prefix, indexed_roots):
        return shown_as
    return uncompiled_view(shown_as, config)


def _plain_name(
    indexed_roots: Sequence[IndexedRoot],
    tellable: Callable[[str], bool],
    name: str,
    *,
    store: storage.StorageFacade,
    location: str | None,
) -> bool:
    """Whether the indexed file *name* can be named to a caller who sees no private value: a
    note not compiled yet is left out when its file name or its uid holds one."""
    if "/" not in name or not is_uncompiled_display_prefix(name, indexed_roots):
        return True
    if not tellable(name):
        return False
    path, _ = resolve_hit_path(name, store, indexed_roots, location=location)
    if path is None:
        return True
    try:
        meta, _ = parse_frontmatter(_read_page_text(path))
    except _PAGE_READ_ERRORS:
        return False
    return tellable(str(meta.get("uid") or "")) if isinstance(meta, dict) else True


def _reorder_hits_uncompiled_last(
    hits: list[tuple[str, str, float]],
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    indexed_roots: Sequence[IndexedRoot],
    off_corpus_root: Path | None = None,
) -> list[tuple[str, str, float]]:
    """Stable-partition *hits* so an uncompiled raw-intake hit sorts after
    every compiled wiki hit, without changing relative order within either
    group (issue athenaeum#2313, AC5).

    Same "deprioritizes, does not filter" contract as
    :func:`_reorder_hits_by_currency` / :func:`_reorder_hits_by_supersession`
    above — a raw-intake hit that would have appeared still appears (so it
    can be rendered with its ``[uncompiled]`` marker); it is simply no longer
    guaranteed to rank above a compiled wiki page. Unlike those two reorders,
    this needs no frontmatter read: whether a hit is "uncompiled" is decided
    entirely by which root its indexed filename resolves to, never by the
    content of the page itself.

    Called unconditionally — NOT gated on ``history`` like the two reorders
    above. "An uncompiled note ranks below the compiled wiki" is a
    correctness property of what the hit IS (has it been through the
    librarian at all), not a staleness judgment that an explicit historical
    query would want left unapplied.
    """
    compiled: list[tuple[str, str, float]] = []
    uncompiled: list[tuple[str, str, float]] = []
    for hit in hits:
        _, display_prefix = resolve_hit_path(
            hit[0], store, indexed_roots, location=location, off_corpus_root=off_corpus_root
        )
        if is_uncompiled_display_prefix(display_prefix, indexed_roots):
            uncompiled.append(hit)
        else:
            compiled.append(hit)
    return compiled + uncompiled


def _excluded_block_for_hit(
    page_path: Path | None,
    fm: dict[str, object],
    *,
    store: storage.StorageFacade,
    location: str | None = None,
    config: dict[str, object] | None,
    indexes: dict[str, ExcludedRecordIndex],
    usage_classes: Collection[str] | None,
    vault_read_allowed: Callable[[str], bool] | None = None,
    cache_dir: Path | None = None,
) -> str:
    """Render one hit's excluded fields (or their redaction markers), or ``""``.

    The ``with_pii`` join (issue athenaeum#885). Called ONLY for a hit that has
    already survived both Layer-C drops, and only when the caller asked for it.

    It reuses athenaeum#883's public, ``EntityIndex``-free assembly seam
    (:func:`athenaeum.pii.assemble_excluded_read`) and never
    ``read_entity``/``read_entities``: this function already HOLDS the hit's
    fresh frontmatter from the Layer-C re-read, so building an ``EntityIndex``
    to reach the same logic would be a defect, not an optimization detail —
    25.2s of the measured 28.1s per-call cost IS that construction.

    Returns the empty string — never an error — for every case where there is
    nothing to say: no readable page, no ``uid`` on the hit, a page class whose
    mapped surface class is not actually excluded, or no matching record.
    """
    from athenaeum import pii

    if page_path is None:
        return ""

    uid = str(fm.get("uid") or "").strip()
    if not uid:
        # A hit with no uid has nothing to join ON. Not an error, and it must
        # produce no redaction marker either — there is no record to be
        # withholding, so a marker would assert something false.
        return ""

    surface_class = storage.surface_class_for_page_class(str(fm.get("type") or ""), config)
    if not surface_class:
        return ""

    # THE GATE, before any join is attempted: a page class whose mapped surface
    # class is not excluded (every class on a base that maps only
    # `pii: excluded`) resolves to the DEFAULT WIKI ADAPTER. Joining there would
    # scan the wiki root as if it were an excluded surface — reading the corpus
    # back as though it were the excluded store. Return nothing instead; never
    # an error.
    if not is_excluded(surface_class, config):
        return ""

    # athenaeum#3176: on a served process the vault holding this record is
    # asked whether the request's principal may read it, BEFORE the vault is
    # indexed or any record opened. A refusal renders nothing for the hit: the
    # same as a read that never asked for sensitive values.
    if not surface_read_permitted(vault_read_allowed, surface_class, config):
        return ""

    from athenaeum.contact_index_cache import PersistedUidIndex
    from athenaeum.identity_resolution import uid_record_index

    index = indexes.get(surface_class)
    if index is None:
        index = uid_record_index(
            store, config, cache_dir=cache_dir, surface_class=surface_class
        )
        indexes[surface_class] = index

    records = index.records_of(uid)
    record_meta = pii.read_person_records(records, uid=uid, name_files=True)
    if records and not record_meta and isinstance(index, PersistedUidIndex):
        # athenaeum#4295: the index is a cache. A record that no longer carries the uid
        # sends the join to the records themselves, for the rest of this call.
        index = indexes[surface_class] = pii.ExcludedRecordIndex(index.contacts_root)
        records = index.records_of(uid)
        record_meta = pii.read_person_records(records, uid=uid, name_files=True)
    if not record_meta:
        return ""
    fields, redactions, classifications = pii.assemble_excluded_read(
        page_path,
        fm,
        record_meta,
        surface_class=surface_class,
        config=config,
        include_excluded=True,
        usage_classes=usage_classes,
    )
    validity = pii.assemble_excluded_validity(record_meta, fields)
    # Reads BOTH surfaces (issue athenaeum#960): `fm` is this hit's own
    # already-resolved page frontmatter, the same value `assemble_excluded_read`
    # above was given — no extra read needed.
    do_not_email = pii.do_not_email_state(record_meta, fm)

    lines: list[str] = []
    for field_name, values in fields.items():
        lines.append(f"**{field_name}:** {', '.join(values)}")
    for marker in redactions:
        # Withheld and absent must never collapse to the same shape: a field
        # the caller did not receive is reported AS withheld, with how many
        # values exist, rather than simply not appearing.
        lines.append(f"**{marker.field}:** [redacted — {marker.value_count} value(s) on file]")
    if do_not_email.marked:
        # Rendered even with no contact field to show: a record may carry ONLY
        # a do-not-email mark, and dropping the whole block then would hide the
        # single fact that most constrains what a caller may do.
        lines.append(f"**{pii.DO_NOT_EMAIL_FIELD}:** marked")
    if not lines:
        return ""

    facts = _excluded_facts_payload(fields, classifications, validity, do_not_email)
    rendered = "".join(f"{line}\n" for line in lines)
    return rendered + _render_facts_block(facts)


def _excluded_facts_payload(
    fields: Mapping[str, list[str]],
    classifications: Mapping[str, list[Any]],
    validity: Mapping[str, list[Any]],
    do_not_email: Any,
) -> dict[str, object]:
    """The STRUCTURED half of the ``with_pii`` block (issue athenaeum#851).

    "Prose is not an interface." The ``**field:** a@b, c@d`` lines above are
    for a human reading a recall result; a consumer implementing its own
    eligibility policy needs the value, its classification and its validity
    state as parseable fields, and must not have to regex them back out of
    rendered markdown.

    Values are co-indexed exactly as :class:`~athenaeum.pii.EntityRead`
    documents — ``values[i]`` / ``classification`` / ``validity`` describe the
    same value — so the JSON carries the same contract the typed read does.
    """
    contact: dict[str, object] = {}
    for field_name, values in fields.items():
        field_classes = list(classifications.get(field_name, ()))
        field_validity = list(validity.get(field_name, ()))
        contact[field_name] = [
            {
                "value": value,
                "classification": (
                    field_classes[position].to_dict()
                    if position < len(field_classes)
                    else None
                ),
                "validity": (
                    field_validity[position].to_dict()
                    if position < len(field_validity)
                    else None
                ),
            }
            for position, value in enumerate(values)
        ]
    return {
        "contact": contact,
        "do_not_email": do_not_email.to_dict(),
    }


def _render_facts_block(facts: Mapping[str, object]) -> str:
    """Fence *facts* as a labelled JSON block appended to the rendered lines.

    ADDITIVE by design: the ``**field:**`` lines are unchanged, so every
    existing reader of this block keeps working, and a machine consumer gets a
    real interface next to them rather than instead of them.

    ``default=pii.json_date_default`` (issue athenaeum#1002), not a bare
    ``str``: a ``classification["source"]`` value can carry a raw frontmatter
    date, and this is the same coercion point ``read_entity`` uses, so
    recall's ``with_pii`` block cannot render a date differently than the
    typed read does.
    """
    from athenaeum import pii

    payload = json.dumps(
        facts, ensure_ascii=False, sort_keys=True, default=pii.json_date_default
    )
    return f"```json athenaeum-excluded-facts\n{payload}\n```\n"


@dataclass
class _RecallRow:
    """One rendered recall hit plus the token cost the `unprompted` budget
    pack needs — see `_recall_via_backend`. `relevance`/`scope_relation` were
    dropped (issue athenaeum#1353) once tier-weighted, coordinate-fit-weighted
    selection was deleted, and `tier` followed (issue athenaeum#1514) when the
    hot/warm retrieval-cost vocabulary was retired — the unprompted path packs
    `_rows` in its existing (already relevance-ordered) sequence, so relevance,
    scope-relation and tier are none of them selection inputs. Scope relation
    is still rendered into the header, computed locally rather than stored
    here."""

    block: str
    pushed_hit: tuple[str, dict[str, object], int]
    tokens: int


def _recall_via_backend(
    store: storage.StorageFacade,
    query: str,
    top_k: int,
    backend_name: str,
    cache_dir: Path | None,
    indexed_roots: Sequence[IndexedRoot],
    config: dict[str, object] | None = None,
    *,
    location: str | None = None,
    with_pii: bool = False,
    usage_classes: Collection[str] | None = None,
    history: bool = False,
    type_filter: str | Sequence[str] | None = None,
    unprompted: bool = False,
    session_scope: str | None = None,
    tool_use_id: str | None = None,
    session_resolver: Any | None = None,
    vault_read_allowed: Callable[[str], bool] | None = None,
    shown_as: ShownAs = None,
    private_notes: bool = True,
) -> str:
    """Delegate recall to a registered search backend, then format results.

    **How ``with_pii`` layers with the read filters.**
    The three existing layers are untouched and the flag touches only the third:

    - **Layer A (index build)** — untouched. Excluded surfaces are kept out of
      the index two ways, neither of them ``is_embedded``: structurally (the
      excluded root is never in the scanned path set at all) and, as a
      belt-and-suspenders drop, by ``is_pii_flagged`` at build. ``with_pii``
      must NEVER put an excluded value into the FTS5 or vector store —
      excluded fields are not searchable, only resolvable on a hit the corpus
      already produced.
    - **Layer B (in-query predicate)** — untouched. ``with_pii`` is not a
      search-time predicate and never widens the candidate set.
    - **Layer C (render, here)** — where the join happens, strictly AFTER
      the athenaeum#532 ``recallable`` drop. A hit dropped by it never triggers an
      excluded-surface lookup, so the flag cannot be used to probe the
      existence of a record on a page the caller may not read.

    ``history`` (issue athenaeum#904, AC5): the explicit, conservative opt-in
    signal for "this query is asking for history, not the current state" —
    the design brief calls for the MOST conservative detection mechanism, so
    this is a plain boolean rather than inferred from query text (no keyword
    heuristics, no LLM intent classification — the latter would be scope
    creep the issue's Out of scope section explicitly forbids). Default
    ``False`` applies AC4's currency reorder; ``True`` skips it entirely and
    returns hits in the backend's own relevance order, exactly as before this
    issue existed.

    ``unprompted``/``session_scope`` (issue athenaeum#718, re-scoped by
    athenaeum#1353): see :func:`recall_search`'s docstring.
    ``unprompted=False`` (default) is byte-identical to this issue not
    existing — the supersession exclusion and token-budget pack below
    apply ONLY when ``unprompted=True``. There is no tier or
    coordinate-fit re-ranking any more (deleted, issue athenaeum#1353). The
    recall hit header's matched-scope segment
    (:func:`athenaeum.dimensions.scope_relation`) is computed
    unconditionally, on every call, regardless of ``unprompted``; its
    former ``**Tier:**`` half went with the retrieval-cost vocabulary
    (issue athenaeum#1514).
    """
    wiki_path = store.directory("wiki", location=location)
    from athenaeum import contact_patterns, pii
    from athenaeum.dimensions import scope_relation
    from athenaeum.models import parse_access
    from athenaeum.push_metrics import estimate_tokens
    from athenaeum.search import (
        DegradedIndexError,
        apply_relevance_cap,
        backend_for_shown_pages,
        find_personal_page_by_exact_name,
        fts5_index_available,
        get_backend,
        meets_relevance_floor,
        normalize_type_filter,
        page_aliases,
        promote_exact_name_hits,
        reciprocal_rank_fusion,
    )

    effective_cache = resolve_cache_dir(cache_dir)
    if shown_as is not None:
        backend_name = backend_for_shown_pages(backend_name, effective_cache)
    try:
        backend = get_backend(backend_name)
    except KeyError as exc:
        return str(exc)

    # Issue athenaeum#1783: fetch a window WIDER than ``top_k`` so the
    # relevance-bounded cap (applied below, after the reorders) has real
    # withheld candidates to count instead of a backend query that already
    # truncated them away. Same width the hybrid dispatch already widens to
    # (``_HYBRID_CANDIDATE_POOL``) -- reused here rather than a second
    # constant, so "how wide is a widened fetch" has one answer across both
    # the non-hybrid and hybrid paths. ``top_k`` itself remains the cap
    # function's *limit* (AC1: MCP ``recall_search`` keeps passing its
    # caller's own ``top_k``, default 5, unaffected by this widening).
    window = max(top_k, _HYBRID_CANDIDATE_POOL)

    # Every list below is cut to the pages this caller may read before it is ranked with
    # another, cut to *top_k* or counted.
    _refused = storage.refused_locations(store, indexed_roots, location=location)
    may_show = (
        _readable_hits(store, indexed_roots, _refused, location=location) if _refused else None
    )
    raw_shown = raw_files_shown(
        store, config, indexed_roots, private_notes=private_notes, cache_dir=effective_cache
    )
    if raw_shown is not None:
        may_show = functools.partial(_both_show, may_show, raw_shown)

    # What is found, its order and its scores come from the pages as this caller sees them.
    page_view: dict[str, Any] = {}
    if shown_as is not None:
        page_view = {"shown_as": shown_as} if backend_name == "keyword" else {"as_shown": True}

    def _query(engine: Any, **options: Any) -> list[tuple[str, str, float]]:
        options.update(page_view)
        if may_show is not None:
            # Whatever the engine: one that does not take it fails.
            options["readable"] = functools.partial(_may_show_page, may_show)

        def search(n: int) -> list[tuple[str, str, float]]:
            found: list[tuple[str, str, float]] = engine.query(
                query,
                effective_cache,
                n=n,
                wiki_store=store,
                wiki_location=location,
                type_filter=type_filter,
                **options,
            )
            return found

        return _fill_window(search, window, may_show)

    try:
        hits = _query(backend)
    except NotImplementedError as exc:
        return str(exc)
    except DegradedIndexError as exc:
        # athenaeum#489: a degraded/unavailable index must surface as an explicit,
        # actionable error — never as silently-wrong flat-scored hits.
        return (
            f"recall index unavailable{failure_detail(exc) or '.'} "
            "Rebuild it with `athenaeum reindex` and retry."
        )

    # Issue athenaeum#984 (AC1): federate the off-corpus index shard into
    # this SAME recall call. A no-op (``off_corpus_root`` stays ``None``)
    # when ``off_corpus.enabled`` is unset (the default) — see
    # ``athenaeum.off_corpus.query_off_corpus``'s docstring. Queried with
    # the IDENTICAL ``backend_name`` the primary query just used, which is
    # what makes ``merge_ranked_hits``'s score-sort valid (see that
    # function's docstring) — the two hit lists come from the same scorer,
    # just against two different cache dirs/roots, so neither the corpus
    # nor the off-corpus index silently dominates the merge.
    off_corpus_root: Path | None = None
    # athenaeum#3878: imported before the ``try`` whose handler names it.
    from athenaeum import off_corpus

    try:
        # athenaeum#3919: the reader takes the knowledge-root store, which is *store*
        # for its default wiki and for every surface.
        off_corpus_result = off_corpus.query_off_corpus(
            config,
            store,
            effective_cache,
            query,
            get_backend=get_backend,
            degraded_error=DegradedIndexError,
            backend_name=backend_name,
            top_k=window,
            type_filter=type_filter,
            **page_view,
        )
        if off_corpus_result is not None:
            off_corpus_hits, off_corpus_root = off_corpus_result
            if off_corpus_hits and any(
                store.read_refusal(place) is not None
                for place in storage.locations_of_path(store, off_corpus_root / "page.md")
            ):
                off_corpus_hits = []
            tagged_off_corpus_hits = [
                (f"{_OFF_CORPUS_HIT_PREFIX}{filename}", name, score)
                for filename, name, score in off_corpus_hits
            ]
            hits = off_corpus.merge_ranked_hits(hits, tagged_off_corpus_hits, window)
    except off_corpus.OffCorpusConfigError as exc:
        # A misconfigured off_corpus (e.g. an adapter root inside the git
        # tree) must never fail an otherwise-good corpus recall — log and
        # fall back to corpus-only hits, matching the "must never raise
        # for an off-corpus problem" contract query_off_corpus documents.
        log.warning("recall: off_corpus query skipped — misconfigured: %s", exc)

    # Issue athenaeum#964: an unrecognized ``type_filter`` value is NOT an error and
    # never reads as a plain "nothing matched" — it names the classes this
    # deployment actually has, computed against the SAME declared/observed
    # registry the schema-query tool reports (never against
    # ``wiki/_schema/types.md`` alone — an observed-only class must count as
    # recognized too).
    unrecognized_note = ""
    normalized_types = normalize_type_filter(type_filter)
    if normalized_types is not None:
        # Issue athenaeum#1194: the MEMOIZED resolver. This ran a full corpus
        # scan on EVERY `recall(type=...)` call — ~28s per call against the
        # real corpus. Under `serve` it is now computed at most once per
        # process; a one-shot CLI is unaffected (it resolves once either way).
        try:
            known_names = {
                c.name for c in resolve_entity_classes_cached(store, location=location)
            }
            unrecognized = [t for t in normalized_types if t not in known_names]
        except EntityTypesNotUtf8 as exc:
            unrecognized = []
            unrecognized_note = f"\n\nNote: the type filter was not checked: {exc}."
        if unrecognized:
            classes_str = ", ".join(sorted(known_names)) if known_names else "(none)"
            unrecognized_note = (
                f"\n\nNote: type filter value(s) {', '.join(unrecognized)} are not "
                f"a recognized entity class on this deployment. Known classes: "
                f"{classes_str}."
            )

    # Issue athenaeum#1492: relevance floor, resolved per (backend, call path) so
    # the unprompted push path can be tuned independently of an explicit
    # recall_search call (AC3). ``relevance_floor`` is ``None`` at every
    # precedence level by default (AC1) -- this whole block is then a no-op
    # and ``hits`` is unchanged, byte-identical to this issue not existing.
    # See ``resolve_recall_relevance_floor`` / ``meets_relevance_floor`` for
    # what this mechanism does and does not decide; picking a production
    # threshold is explicitly out of scope here.
    relevance_floor = resolve_recall_relevance_floor(
        config, backend_name, unprompted=unprompted
    )
    if relevance_floor is not None:
        hits = [
            hit
            for hit in hits
            if meets_relevance_floor(backend_name, hit[2], relevance_floor)
        ]

    # Issue athenaeum#1792: hybrid rank fusion, vector dispatch only. Gated so
    # the fts5 and keyword paths execute zero code from this block and stay
    # byte-identical to before this issue -- see ``resolve_recall_hybrid``'s
    # docstring for why "default off for fts5" needs no stored default of
    # its own.
    #
    # Reproduces the design the athenaeum#1792 issue proposed: fetch a WIDER
    # candidate pool from EACH backend over the SAME index root, apply each
    # backend's own relevance floor to its own list (never to the fused
    # score -- the mechanism `resolve_recall_relevance_floor` /
    # `meets_relevance_floor` already enforces per-backend direction for),
    # then fuse via reciprocal rank fusion and truncate to `top_k`.
    #
    # BOTH sides are re-queried at `_HYBRID_CANDIDATE_POOL` width, not
    # just fts5's: RRF sums `1/(k+rank)` across every list a hit appears in,
    # so a hit present in BOTH lists always outranks one present in only
    # one, however well that single list ranks it. With the vector side
    # left at its native `top_k` (5), at most `top_k` hits can ever be
    # "present in both" -- once that many overlap, the fused top-k IS that
    # intersection and NO fts5-only hit can enter regardless of its fts5
    # rank, which made an earlier version of this block's fts5-only
    # widening a no-op (measured: 15->30 changed nothing). Widening the
    # vector side too raises that ceiling.
    #
    # This SUPERSEDES ``hits`` (the off-corpus-federated, floor-filtered,
    # `top_k`-sized vector list computed above) as the fusion's primary
    # list when hybrid actually runs -- the widened vector-only requery
    # below does NOT carry the athenaeum#984 off-corpus federation (a
    # second, off-corpus-scoped widened query is out of this issue's
    # scope). Rather than silently DISCARD the off-corpus hits
    # ``merge_ranked_hits`` already folded into ``hits`` above (which a
    # bare "fuse and overwrite" would do), hybrid is skipped entirely --
    # same as the missing-fts5-index branch below -- with a logged warning,
    # whenever this call actually federated an off-corpus root. The
    # `top_k`-sized ``hits`` computed above (off-corpus hits included)
    # remains the result. off_corpus is dark-by-default, so this only fires
    # for a deployment that has explicitly configured BOTH off_corpus and
    # vector hybrid.
    if backend_name == "vector" and resolve_recall_hybrid(config):
        if off_corpus_root is not None:
            log.warning(
                "recall: hybrid ranking skipped for this call -- off-corpus "
                "federation (root %s) was applied and the hybrid dispatch "
                "does not yet re-run it against the widened candidate pool; "
                "falling back to vector-only ranking so the off-corpus hits "
                "already folded into the result are not silently dropped.",
                off_corpus_root,
            )
        elif not fts5_index_available(effective_cache):
            log.warning(
                "recall: hybrid ranking requested for the vector backend but "
                "no FTS5 index exists at %s -- falling back to vector-only "
                "ranking. Build one (e.g. `athenaeum reindex`) to enable "
                "hybrid fusion.",
                effective_cache,
            )
        else:
            try:
                wide_vector_hits = _query(backend)
                # Issue athenaeum#1789 cross-lane regression (tracked against
                # athenaeum#1800): the FTS5 arm fed into the hybrid fusion is
                # deliberately queried metadata_only=True here, excluding the
                # `body` column athenaeum#1789 added to the FTS5 index. Direct
                # FTS5 recall (the `hits = backend.query(...)` call above, and
                # any caller with search_backend="fts5") is UNAFFECTED and
                # keeps full body indexing -- this restriction is scoped to
                # this one caller, the fusion's secondary list, via a
                # query-time FTS5 column filter (no second index). See
                # `FTS5Backend.query`'s `metadata_only` docstring for why a
                # single _BM25_WEIGHTS value could not serve both this path
                # and direct FTS5 recall at once.
                fts5_hits = _query(get_backend("fts5"), metadata_only=True)
            except (NotImplementedError, DegradedIndexError) as exc:
                log.warning(
                    "recall: hybrid ranking's widened side query failed (%s) -- "
                    "falling back to vector-only ranking.",
                    exc,
                )
                wide_vector_hits = None
                fts5_hits = None
            if wide_vector_hits is not None and fts5_hits is not None:
                if relevance_floor is not None:
                    wide_vector_hits = [
                        hit
                        for hit in wide_vector_hits
                        if meets_relevance_floor("vector", hit[2], relevance_floor)
                    ]
                fts5_floor = resolve_recall_relevance_floor(
                    config, "fts5", unprompted=unprompted
                )
                if fts5_floor is not None:
                    fts5_hits = [
                        hit
                        for hit in fts5_hits
                        if meets_relevance_floor("fts5", hit[2], fts5_floor)
                    ]
                hits = reciprocal_rank_fusion(
                    wide_vector_hits,
                    fts5_hits,
                    n=window,
                    k=resolve_recall_hybrid_k(config),
                    secondary_weight=resolve_recall_hybrid_fts5_weight(config),
                    guard_rank=resolve_recall_hybrid_guard_rank(config),
                )

    # Issue athenaeum#1967 (AC3) -- the operator ruling: an `access: personal`
    # page must be reachable BY NAME in default recall even when every
    # backend above ranked it arbitrarily far past `top_k` (AC1 traced the
    # omission to the ranking layer, not to any filter -- see
    # `find_personal_page_by_exact_name`'s docstring). Prepending
    # (rather than appending) guarantees survival through the relevance cap
    # below regardless of where the real ranking buried it; declining the
    # rescue when an explicit `type=` filter would be violated keeps this
    # from surprising a caller who deliberately narrowed by type.
    personal_rescue = find_personal_page_by_exact_name(
        query, effective_cache, store, location=location, shown_as=shown_as
    )
    if personal_rescue is not None:
        rescue_filename, rescue_name, rescue_type = personal_rescue
        type_ok = normalized_types is None or (
            rescue_type is not None and rescue_type in normalized_types
        )
        # ``hits`` here is the WINDOW-wide fetch (``window =
        # max(top_k, _HYBRID_CANDIDATE_POOL)``), not the ``top_k``-wide
        # rendered slice — a buried personal page is typically already
        # IN this list, just past index ``top_k``, where the relevance
        # cap below would still drop it. Dedup-then-prepend handles both
        # shapes: entirely absent from the window, or present but
        # buried past ``top_k``.
        existing_index = next(
            (i for i, h in enumerate(hits) if h[0] == rescue_filename), None
        )
        needs_rescue = type_ok and (existing_index is None or existing_index >= top_k)
        if needs_rescue:
            if existing_index is not None:
                rescue_score = hits[existing_index][2]
                hits = [h for i, h in enumerate(hits) if i != existing_index]
            else:
                rescue_score = hits[0][2] if hits else 0.0
            hits = [(rescue_filename, rescue_name, rescue_score), *hits]

    # A page the query names exactly (name, then alias) comes first, whatever
    # the backends scored.
    hits = promote_exact_name_hits(
        hits,
        query,
        effective_cache,
        functools.partial(
            hit_frontmatter,
            store=store,
            indexed_roots=indexed_roots,
            location=location,
            shown_as=shown_as,
            config=config,
        ),
        limit=window,
        types=normalized_types,
        config=config,
        keep=None if may_show is None else functools.partial(_may_show_page, may_show),
    )

    hits = drop_vanished_hits(
        hits, store, indexed_roots, location=location, off_corpus_root=off_corpus_root
    )
    if shown_as is not None:
        tellable = storage.tellable_name(config)
        hits = [
            hit
            for hit in hits
            if _plain_name(indexed_roots, tellable, hit[0], store=store, location=location)
        ]

    if not hits:
        return f"No wiki pages matched query: {query!r}{unrecognized_note}"

    # Issue athenaeum#904 (AC4/AC5): currency-aware reorder, skipped entirely in
    # history mode. Reorders only — never changes which hits are present or
    # how many, so every filter/count below is unaffected by this call.
    #
    # Issue athenaeum#1493 (AC1/AC4): supersession reorder, same ``history`` gate —
    # an explicit historical query gets no currency-style demotion of any
    # kind. Applied AFTER the currency reorder as a separate stable-partition
    # pass (see that function's docstring for why this stays two passes
    # instead of one combined predicate).
    #
    # Issue athenaeum#1783 regression fix: both reorders are stable partitions
    # that sink a deprioritized hit to the END of whatever list they are
    # given (see each function's own docstring: "never widens the candidate
    # pool beyond what the caller asked for" / a partition "so a declared-
    # superseded page sorts after every other hit"). Both were written, and
    # tested (athenaeum#904, athenaeum#1493), against a ``hits`` that was
    # ALWAYS exactly ``top_k``-wide — before this issue widened the fetch to
    # ``window``, reordering the fetched set didn't need to distinguish "the
    # top_k that will render" from "extra candidates fetched only to count
    # overflow". Reordering the FULL widened ``hits`` sinks a superseded/
    # stale hit to the end of the WIDE list rather than just below its own
    # replacement -- past the ``top_k`` cut far more often than the pre-
    # widening behavior did (measured: a page ranked #2 by raw score, demoted
    # below its #1 replacement, used to still land inside a ``top_k``-wide
    # reorder; inside a ``window``-wide reorder it can be sunk behind a dozen
    # unrelated, non-deprioritized candidates instead and fall out of
    # ``top_k`` entirely). Scoping both reorders to the ``top_k``-sized head
    # of ``hits`` restores that pre-existing, tested invariant for the
    # RENDERED set — the identical set a narrower ``n=top_k`` fetch would
    # have reordered — while the untouched tail (``hits[top_k:]``, never
    # rendered in relative order, only counted+typed by the cap below) needs
    # no reordering at all.
    _reorder_head = hits[:top_k]
    _reorder_tail = hits[top_k:]
    # Ranking and counting read candidates, returned or not: one scan (athenaeum#4229).
    # Each hit rendered below is read again outside it, so it keeps its own row.
    _ranking_reads: dict[Any, Any] = {}
    with storage.scan_checks(_ranking_reads):
        if not history:
            _reorder_head = _reorder_hits_by_currency(
                _reorder_head,
                store=store,
                location=location,
                indexed_roots=indexed_roots,
                off_corpus_root=off_corpus_root,
            )
            _reorder_head = _reorder_hits_by_supersession(
                _reorder_head,
                store=store,
                location=location,
                indexed_roots=indexed_roots,
                off_corpus_root=off_corpus_root,
            )
        # Issue athenaeum#2313 (AC5): unlike the two reorders above, this one runs
        # unconditionally — see _reorder_hits_uncompiled_last's docstring for why
        # `history` does not gate it.
        _reorder_head = _reorder_hits_uncompiled_last(
            _reorder_head,
            store=store,
            location=location,
            indexed_roots=indexed_roots,
            off_corpus_root=off_corpus_root,
        )
    hits = _reorder_head + _reorder_tail

    # Issue athenaeum#1783: the ONE relevance-bounded cap, applied AFTER the
    # reorders above (so the KEPT order below is exactly what those
    # reorders produced -- "the rendered order is unchanged") and BEFORE
    # the render loop (so a withheld hit past ``top_k`` never pays that
    # loop's frontmatter read/parse/snippet cost -- only ``_cap_type_of``
    # below does, and only for the withheld tail). ``hits`` has already
    # cleared the configured relevance floor (the floor block above, and --
    # on the hybrid path -- each side's own floor applied before fusion).
    #
    # ``_window_exhausted``: the fetch above asked for ``window`` hits and
    # got at least that many back, so there may be MORE beyond what this
    # call ever fetched -- the withheld count below is then a LOWER BOUND,
    # not exact (AC: "when the fetch window was exhausted, the count is
    # marked as a lower bound").
    _window_exhausted = len(hits) >= window

    def _cap_type_of(hit: tuple[str, str, float]) -> str | None:
        # Called ONLY for a hit past ``top_k`` (see
        # ``apply_relevance_cap``'s docstring) -- a KEPT hit resolves its
        # type in the render loop below exactly as it always has, never
        # here, so this never duplicates that read for the common case.
        page_path, label = resolve_hit_path(
            hit[0], store, indexed_roots, location=location, off_corpus_root=off_corpus_root
        )
        if page_path is None or not local.probe(page_path).is_file:
            return None
        try:
            fm, _ = _read_page(page_path, _view_of(label, shown_as, indexed_roots, config))
        except _PAGE_READ_ERRORS:
            return None
        return resolve_page_type(fm) or None

    with storage.scan_checks(_ranking_reads):
        hits, _withheld_by_type = apply_relevance_cap(hits, top_k, type_of=_cap_type_of)
    _overflow_line = _render_recall_overflow_line(
        _withheld_by_type, at_least=_window_exhausted
    )

    tokens = tokenize_keyword_query(query)

    # Issue athenaeum#532: only enforce the ``recallable`` policy when the config
    # actually defines a non-default storage policy — a strict no-op (including
    # for unreadable/stale hits) for any base with no ``storage:`` config.
    enforce_recallable = storage_policy_configured(config)

    # Issue athenaeum#2538 (AC2): how many of a parent hit's sub-pages the
    # Sub-pages line names before folding the rest into a remainder count.
    # Resolved once per call, not per hit -- it is a deployment-wide dial,
    # not a per-page property.
    _sub_pages_cap = resolve_recall_sub_pages_cap(config)

    # Render each hit, applying Layer C: re-check the FRESH on-disk
    # frontmatter so a stale index cannot leak a withheld page's title, tags,
    # snippet, OR body. Rendered blocks are collected first so the "Found N"
    # header counts only the rendered hits.
    # Issue athenaeum#718: rows are collected here first (block text + the
    # tier + rendered-block token cost) rather than appended straight into
    # `blocks`/`_pushed_hits`, so an `unprompted=True` call can supersession-
    # filter and budget-pack the FINAL set below without re-deriving any of
    # this per-hit work. With `unprompted=False` (default) every row
    # collected here survives unchanged, in the same order — byte-identical
    # to this issue not existing.
    _rows: list[_RecallRow] = []
    # Issue athenaeum#885: ONE index per surface class for the WHOLE call, shared
    # across all top_k hits — never one scan per hit. Keyed by surface class
    # because different hits can map to different excluded surfaces. Each index
    # loads lazily on its first lookup, so a class no hit resolves to costs
    # nothing, and a call with `with_pii` unset never touches this at all.
    excluded_indexes: dict[str, ExcludedRecordIndex] = {}
    # Issue athenaeum#1845: same one-index-per-call discipline for the
    # ``**Links:**`` line's uid -> name lookup. Constructed here, used only
    # from inside the loop, and inert (no filesystem access at all) for a
    # call whose hits carry no outbound links.
    link_names = _LinkNameIndex(
        store,
        resolve_locator_surfaces(wiki_path.parent, config),
        location=location,
        shown_as=shown_as,
    )
    found_aliases: list[str] = []
    for filename, name, score in hits:
        page_path, display_prefix = resolve_hit_path(
            filename,
            store,
            indexed_roots,
            location=location,
            off_corpus_root=off_corpus_root,
        )
        body = ""
        view = _view_of(display_prefix, shown_as, indexed_roots, config)
        display_name: object = name if view is None else view(name)
        tags: object = "\u2014"
        fm: dict[str, object] = {}
        readable = False
        if page_path is not None and local.probe(page_path).is_file:
            try:
                fm, body = _read_page(page_path, view)
                display_name = fm.get("name", display_name)
                tags = fm.get("tags", "\u2014")
                readable = True
            except _PAGE_READ_ERRORS:
                pass

        # Issue athenaeum#532 (H4): honor the storage-adapter ``recallable`` corpus
        # policy at the same render layer. A hit whose entity class routes to a
        # surface with ``recallable: false`` is dropped even if it slipped into
        # the index — the ``recallable`` capability the storage contract
        # promises, enforced fail-closed against fresh on-disk frontmatter (a
        # class flipped to non-recallable since the last rebuild cannot leak).
        # NO-OP by default: with no ``storage:`` config ``enforce_recallable``
        # is False and this is skipped entirely. If we couldn't read the file we
        # cannot verify the class, so (fail-closed) withhold the hit.
        if enforce_recallable:
            if not readable:
                continue
            page_type = str(fm.get("type") or "")
            if not is_recallable(page_type, config):
                continue

        # Issue athenaeum#885: the excluded-field join, LAST — after both drops
        # above. Skipped entirely (and costing zero scans) when `with_pii` is
        # unset, which is what keeps the default path byte-identical.
        excluded_block = ""
        if with_pii:
            excluded_block = _excluded_block_for_hit(
                page_path,
                fm,
                store=store,
                location=location,
                config=config,
                indexes=excluded_indexes,
                usage_classes=usage_classes,
                vault_read_allowed=vault_read_allowed,
                cache_dir=cache_dir,
            )

        if isinstance(tags, list):
            # Issue athenaeum#1491: YAML 1.1 parses unquoted ambiguous scalars
            # (times like `9:00` -> sexagesimal int 540, `true`/`no` -> bool,
            # `1.5` -> float, `2026-01-01` -> date) as non-str list elements,
            # so the container-only `isinstance(tags, list)` check above does
            # not guarantee every ELEMENT is a str -- ", ".join(tags) then
            # raises TypeError on the first non-str item. Coerce per element.
            #
            # This renders `str(t)` verbatim (e.g. "540", not "9:00").
            # Recovering the originally-authored text is deliberately NOT
            # attempted: YAML's sexagesimal grammar is lossy in the reverse
            # direction -- `9:00`, `09:00`, and `0:09:00` all fold to
            # different ints, but a single int cannot be mapped back to one
            # unique original spelling (e.g. 90 has no principled way to
            # choose between "1:30" and other readings). A "reconstruct the
            # text" heuristic would produce a plausible-looking guess with no
            # fidelity guarantee, which is worse than an honest str(int).
            tags = ", ".join(str(t) for t in tags)
        snip = _snippet(body, tokens) if body else ""
        # Issue athenaeum#325: compact provenance/context header from the FRESH
        # on-disk frontmatter (same ``fm`` the Layer-C re-read populated).
        # Each field omits at its default, so an uncontested/unscoped page
        # stays nearly as terse as before; a contradiction-flagged page
        # surfaces a Status line pointing at the pending-question queue.
        meta_lines = _recall_metadata_lines(fm)
        meta_block = "".join(f"{line}\n" for line in meta_lines)
        # Issue athenaeum#964: uid + type on EVERY hit — without a uid an agent can
        # only reach `read_entity` by string-parsing the `<uid>-<slug>.md`
        # filename (exactly the storage-layout parsing
        # `docs/design/one-way-in-one-way-out.md` exists to prevent). Always
        # rendered (never omit-at-default like the athenaeum#325 header above), since
        # "go dig further" is the whole point of the field.
        uid = str(fm.get("uid") or "—")
        page_type = resolve_page_type(fm) or "—"
        # Issue athenaeum#2538 (AC1/AC2): a hit on a child names its parent;
        # a hit on a parent names its sub-pages (capped, with a remainder
        # count). Reads the relation only through `fm` (already in memory)
        # -- zero extra file reads for a hit with no relation at all (AC6).
        # Both lines pass through the SAME policy filter the hit
        # itself just passed (AC3).
        relation_block, _relation_uids = _render_relation_lines(
            fm,
            names=link_names,
            enforce_recallable=enforce_recallable,
            config=config,
            sub_pages_cap=_sub_pages_cap,
        )
        # Outbound `[[wikilink]]` targets (issue athenaeum#964) — the cheap,
        # deterministic half of "return related records" the issue scopes in
        # (inbound backlinks need a new index and are explicitly out of
        # scope). Omitted entirely when the page has none, so the hit renders
        # unchanged in that case (no empty "**Links:**" line).
        # Issue athenaeum#1845: each target renders as `<uid> — <name>`,
        # the name read from the TARGET page's own frontmatter, so a reader
        # can judge whether an edge is worth following instead of guessing
        # from an opaque uid. An unresolvable target keeps rendering as the
        # bare uid. Which targets are rendered, and in what order, is
        # unchanged -- this is spelling, not selection.
        # Issue athenaeum#2538 (AC4): a uid already named on the Parent/
        # Sub-pages lines is dropped from Links so it is never repeated.
        _outbound_uids = _extract_outbound_links(body) if body else []
        if _relation_uids:
            _outbound_uids = [u for u in _outbound_uids if u not in _relation_uids]
        links_line = _render_outbound_links(_outbound_uids, link_names)
        # Issue athenaeum#1730: resolve the footnote markers the SNIPPET
        # actually cites against the page's own footnote definitions, so a
        # caller reaching a sentence in a recall hit reaches that sentence's
        # source in one hop instead of re-fetching the page and parsing
        # markdown. Scoped to the snippet on purpose — resolving the page's
        # whole bibliography onto an excerpt would reinstate exactly the
        # page-level union this issue removes. Omitted entirely when the
        # snippet cites nothing, so a hit on a page with no inline markers
        # renders byte-identically to before.
        footnotes_block = ""
        if snip and body:
            cited = resolve_markers(body, _cited_marker_labels(snip))
            if cited:
                rendered = "".join(
                    f"- [^{label}] → {source}\n" for label, source in cited.items()
                )
                footnotes_block = f"**Footnotes:**\n{rendered}"
        # Issue athenaeum#718: matched-scope header segment — computed on
        # EVERY hit, unconditionally (not gated on `unprompted`), so the
        # consuming agent sees why a hit was pushed regardless of which
        # recall mode produced it. Issue athenaeum#1514 dropped this
        # segment's `**Tier:** hot|warm` half along with the retrieval-cost
        # vocabulary itself; the scope half is omit-at-default exactly as
        # before (rendered only when a `session_scope` was supplied AND the
        # page carries a `claimed_scope`).
        relation = scope_relation(fm, session_scope)
        scope_block = f"**Scope:** {relation}\n" if relation is not None else ""
        # Issue athenaeum#2313 (AC5): a raw-intake hit (any
        # `recall.extra_intake_roots` entry) has not been through the
        # librarian — mark it so a reader can tell it apart from a compiled
        # wiki page at a glance, the same way `_reorder_hits_uncompiled_last`
        # above already ranks it below one.
        uncompiled_marker = (
            " [uncompiled]"
            if is_uncompiled_display_prefix(display_prefix, indexed_roots)
            else ""
        )
        block = (
            f"{display_name} (score: {score:.1f}){uncompiled_marker}\n"
            f"**Path:** {display_prefix if shown_as is None else shown_as(display_prefix)}\n"
            f"**Tags:** {tags}\n"
            f"**Uid:** {uid}\n"
            f"**Type:** {page_type}\n"
            f"{meta_block}{scope_block}{relation_block}{links_line}"
            f"{footnotes_block}{excluded_block}\n"
            f"{snip}\n"
        )
        # Issue athenaeum#718: meter the FULLY RENDERED block --
        # path/tags/uid/type/meta/scope/links/excluded headers
        # plus the snippet -- never just `snip` alone. The token
        # budget must bound what actually gets pushed into the
        # session; metering only the snippet undercounts by the
        # header overhead (which this issue's own scope segment
        # adds to) and lets the budget be consistently overrun.
        # A page found by an alias shows that alias, so the caller can see why
        # it is here, and the no-page-mentions line below does not deny it.
        # An ``access: confidential`` page, and an alias holding an address or a
        # number, count as found but are not spelled out in a header line.
        if not unprompted:
            matched = matched_aliases(query, page_aliases(fm, config), block)
            found_aliases.extend(matched)
            matched = [
                alias
                for alias in matched
                if parse_access(fm) != "confidential"
                and not contact_patterns.find_inline_emails(alias)
                and not pii.find_inline_phones(alias)
            ]
            if matched:
                block = block.replace(
                    "**Type:** ", f"**Matched alias:** {'; '.join(matched)}\n**Type:** ", 1
                )
        block_tokens = estimate_tokens(block)
        _rows.append(
            _RecallRow(
                block=block,
                # Issue athenaeum#1567: the ledger element carries the SAME
                # already-computed block token count as `tokens` below, not
                # the raw snippet text -- `build_push_record` metered the
                # snippet alone, which saturates at 100 tokens (400 chars /
                # 4) regardless of how large the fully rendered block is.
                pushed_hit=(filename, fm, block_tokens),
                tokens=block_tokens,
            )
        )

    # Issue athenaeum#718, re-scoped by athenaeum#1353: the unprompted push
    # path packs `_rows` — already in relevance order from the
    # backend/currency-reorder above — into the configured token budget.
    # There is no tier restriction and no coordinate-fit re-ranking here
    # any more (issue athenaeum#1353 deleted the tier-weighted `push_score` /
    # `select_for_push`: tier-weighted selection had no production caller
    # and duplicated the real spec, which lives in
    # `athenaeum.context._apply_budget`; issue athenaeum#1514 then retired
    # the hot/warm vocabulary itself). `unprompted=False` (default)
    # skips this entirely: `_rows` keeps every hit, in the same relevance
    # order the backend/currency-reorder already produced.
    if unprompted and _rows:
        # Issue athenaeum#1493 (AC6): EXCLUDE superseded pages from the unprompted
        # push path specifically — a decision, not an inheritance from the
        # explicit-call path's demote+mark above. The issue's own framing:
        # the agent did not ask, so unlike an explicit `recall` call it has
        # no context for adjudicating two conflicting pages it was simply
        # handed. Demote-and-mark alone is not a safe default for content
        # pushed into a turn unprompted; the explicit path (this branch not
        # taken) is unaffected and keeps a superseded page reachable, ranked
        # below its replacement, and marked.
        _rows = [row for row in _rows if not _is_superseded(row.pushed_hit[1])]
    if unprompted and _rows:
        budget = resolve_push_token_budget(config)
        _packed: list[_RecallRow] = []
        _total_tokens = 0
        for row in _rows:
            if _total_tokens + row.tokens > budget:
                continue
            _packed.append(row)
            _total_tokens += row.tokens
        _rows = _packed

    blocks: list[str] = [row.block for row in _rows]
    _pushed_hits: list[tuple[str, dict[str, object], int]] = [row.pushed_hit for row in _rows]
    if not blocks:
        _no_match = f"No wiki pages matched query: {query!r}{unrecognized_note}"
        return _no_match

    parts: list[str] = [f"Found {len(blocks)} matching pages:\n"]
    for rank, block in enumerate(blocks, 1):
        parts.append(f"### {rank}. {block}")

    # Issue athenaeum#711: record the push AFTER blocks are finalized (never before —
    # instrumentation must observe exactly what was pushed, never influence
    # it) and wrapped so any failure here can never surface as a recall
    # failure. Best-effort no-op when instrumentation is disabled (see
    # `recall_settings.resolve_push_metrics_enabled`) or no session id is available.
    try:
        from athenaeum import push_metrics

        # Issue athenaeum#1541: attribute the push to the session that made
        # THIS call, not to whatever id was in the environment when this
        # server process was spawned. `os.environ` is frozen at spawn and
        # Claude Code rotates a conversation's session id (compaction/resume)
        # without restarting the stdio server, so `resolve_session_id()` alone
        # pins every recall of a long-lived server to the conversation's
        # ORIGINAL id — while the per-turn sidecar hook records the current
        # one. That divergence is what makes the pushed-then-pulled overlap
        # structurally unrenderable.
        #
        # `session_resolver` joins this request's `claudecode/toolUseId` into
        # the transcript that contains it; a call with no such id (every
        # non-MCP caller) short-circuits to the env id with zero I/O. Either
        # way the answer arrives STAMPED — a fallback is recorded as
        # unresolved rather than substituted silently (issue athenaeum#1513).
        #
        # A caller that supplies NEITHER (the `athenaeum recall` CLI, the demo
        # — every short-lived, fresh-`os.environ` process) attempts no
        # attribution and writes no stamp. Its env id is not suspect, and
        # marking it `env-unresolved` would raise a false alarm on a
        # trustworthy row; an absent key already means "provenance unknown",
        # which is the honest reading. The stamp is reserved for the writer
        # whose environment can actually go stale.
        if session_resolver is None and tool_use_id is None:
            attribution = push_metrics.SessionAttribution(push_metrics.resolve_session_id(), "")
        else:
            resolver = session_resolver or push_metrics.ToolUseSessionResolver()
            resolve_session = resolver.resolve
            attribution = resolve_session(tool_use_id)
        session_id = attribution.session_id
        if session_id:
            record = push_metrics.build_push_record(
                session_id=session_id,
                query=query,
                backend=backend_name,
                hits=_pushed_hits,
                session_attribution=attribution.attribution,
            )
            push_metrics.record_push(record, cache_dir=cache_dir, config=config)
    except Exception:  # recall must never fail over telemetry
        log.debug("push-metrics: push-record instrumentation failed", exc_info=True)

    # Issue athenaeum#1783: the overflow breadcrumb, appended after every
    # rendered block -- computed once, above, from what the cap withheld
    # (never re-derived here from ``blocks``/``_rows``, which only ever
    # shrink further past the cap and would silently under-report).
    result = "\n".join(parts) + unrecognized_note
    if _overflow_line:
        result = f"{result}\n\n{_overflow_line}"
    # Issue athenaeum#3033: say so, once, when the query names something no
    # shown page mentions -- the abstention case, where the agent otherwise
    # re-searches the full name, the surname and the given name before it
    # gives up. Checked against the rendered blocks (exactly what the agent
    # reads) and only on an explicit call: the unprompted push path has no
    # agent question to answer.
    if not unprompted:
        _unmatched_line = render_unmatched_names_line(
            unmatched_name_terms(query, "\n".join([*parts, *found_aliases]))
        )
        if _unmatched_line:
            result = f"{result}\n\n{_unmatched_line}"
    return result
