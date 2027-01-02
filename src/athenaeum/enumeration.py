# SPDX-License-Identifier: Apache-2.0
"""Generalized ENUMERATION primitive (issue athenaeum#965).

``recall`` narrows a **relevance-ranked** search — it cannot answer "give me
every entity of type X whose field Y matches, ordered by field Z" because
there is no query text to rank against (see ``docs/design/recall-architecture.md``
§"Type filter..." for why the type filter alone does not solve this). This
module is the distinct code path the issue asks for: given a DECLARED entity
type, zero or more field predicates, a sort key, and a limit — and no query
string at all — return every matching page, deterministically ordered and
paginated.

**Backend (AC amendment 3).** Enumeration reads the converged filterable-
metadata store issue athenaeum#964 built: :class:`athenaeum.search.FTS5Backend`'s
SQLite ``wiki`` table, specifically its ``type UNINDEXED`` column — the SAME
column ``recall``'s ``type_filter`` predicate already applies (see
:meth:`athenaeum.search.FTS5Backend.candidates_by_type`). This is a plain
indexed ``WHERE type = ?``, never routed through FTS5 ``MATCH``/BM25 ranking,
and it is what makes the athenaeum#964 -> athenaeum#965 dependency real: enumeration
cannot run without that column existing. It is deliberately NOT the
``keyword`` backend's full-corpus scan-on-query traversal (the issue's own
original Plan step 2, superseded by the 2026-08-20 amendment) — that would be
a second, independently-drifting frontmatter scanner duplicating work the
type-indexed SQL query already does for free.

That store has only seven columns (``filename``, ``name``, ``tags``,
``aliases``, ``description``, ``audience``, ``type``) — it does not, and per
the issue's "no new index structures" constraint must not, carry arbitrary
frontmatter fields like ``current_company`` or ``do_not_email``. So the type
column narrows the CANDIDATE set (bounded to pages of the requested type,
not the whole corpus), and this module reads each candidate's frontmatter
fresh from disk — the same "trust the index for narrowing, re-read fresh
frontmatter for content and authorization" pattern every other read layer in
this codebase already uses (Layer C in ``recall``, the CLI's ``cmd_recall``,
``entity_schema``'s field-key scan). It is bounded by the type-filtered
candidate count, not a fresh unconditional corpus-wide scan.

**Pages with a past ``valid_until`` are listed (issue athenaeum#3321).** The
index applies ``recall``'s validity window (issue athenaeum#308) and leaves out
a page whose ``valid_until`` has passed. On an entity page that date usually
records when a relationship ended (a former client, a past employer), not
when the entity stopped existing, and enumeration lists entities. So it
also reads the files the index leaves out and adds the ones excluded ONLY
for their ``valid_until``
(:meth:`athenaeum.search.FTS5Backend.expired_candidates_by_type`). The extra
reads are bounded by the number of unindexed files, which the index build
re-reads on every run anyway. Deprecated, PII-flagged and
embedding-excluded pages stay out, as before. A ``bucket: daily`` page keeps
its existing behaviour: the index never drops it for its ``valid_until``
(issue athenaeum#904), so it was already listed, and it leaves the listing when
the decay sweep removes it from the live tree. A caller that wants only
current relationships filters on a field, for example with a predicate.

**Pages left out by the recall globs are listed (issue athenaeum#4447).**
``recall.include_globs`` and ``recall.exclude_globs`` say which pages the index
holds. The same pass over unindexed files lists the ones they leave out.

**Type values and field names (AC 3).** Permitted type values are derived
from :func:`athenaeum.entity_schema.resolve_entity_classes` — the SAME
resolver ``recall``'s dynamic tool-schema description and the ``entity_schema``
MCP tool already use (issue athenaeum#964) — never a hardcoded list. Predicate
and output field names are intentionally OPAQUE at the API boundary, exactly
like ``recall``'s ``type`` filter already is (``docs/design/recall-architecture.md``:
"never validated against wiki/_schema/types.md"): frontmatter is open-schema
(:func:`athenaeum.models.parse_frontmatter`'s own contract), so a predicate on
a field this deployment doesn't use simply matches nothing rather than being
rejected. ``entity_schema``'s reported ``fields`` per class is where a caller
DISCOVERS what is predicable — this module does not re-validate against it.

**PII-gated fields (AC amendment 1; narrowed by athenaeum#1122).** The gate
exists for fields whose VALUE is not itself sensitive but whose presence is a
durable, cross-system identifier — a key that lets a holder join this
person's wiki page to an out-of-band store. ``google_contact_*`` is exactly
that: a join key into a contact system outside the corpus. Gating it means a
caller must opt in (``include_sensitive=True``, the identical flag CONTRACT
``recall(include_sensitive=...)`` already uses — a boolean gate a caller opts into,
not the excluded-surface RECORD JOIN ``recall(include_sensitive=True)`` performs for a
person's contact data, see ``pii.assemble_excluded_read``) before this module
will use it as a predicate or return it as an output field, from the SAME
on-page frontmatter every other field is read from. Referencing a gated
field without the flag raises ``ValueError`` up front rather than silently
omitting it, so a caller cannot mistake "I forgot the flag" for "this field
has no value".

``do_not_email`` was gated here since ``athenaeum.enumeration``'s own
introduction (issue athenaeum#965 AC amendment 1) until athenaeum#1122, on the
theory that anything touching a person's email relationship warranted the
same guard as a contact join key. The operator
ruled that theory wrong: ``do_not_email`` is a suppression-opt-out BOOLEAN on
ordinary on-page frontmatter, with no excluded-surface record join and no
durable identifier value to protect — the same shape as ``current_company``
or any other plain field this module never gated. Gating it bought no
privacy protection while imposing a real cost: it made the SAFEST possible
question — "who may I *not* contact" (``enumerate_entities(predicates=["do_not_email
!= true"])``, the `ne`-predicate's own motivating example above) — require a
*broader* grant than asking who someone works for. athenaeum#1122 removed
``do_not_email`` from ``_PII_GATED_EXACT_FIELDS`` (now empty) and
deliberately did not add ``do_not_email_reason`` / ``do_not_email_date`` in
its place, for the same reason: a reason string and a date are no more a
durable cross-system identifier than the boolean they annotate. This is
unrelated to, and does not change, the separate ``recall`` / ``read_entity``
reverse-lookup path, where ``include_sensitive=True`` stays required because there the
lookup KEY is an email address on the excluded surface (see
``docs/extending/authorized-reader-contract.md``) — this module never looks anything
up by address.

A caller that needs the full excluded-surface record for an enumerated hit
still follows up with ``recall(include_sensitive=True)`` or ``read_entity`` by the
returned ``uid`` — reusing that join here for every type-filtered candidate
would be a materially heavier operation with no acceptance criterion asking
for it, and this module's job is discovery (which uids match), not the deep
contact read.

**Pagination (AC amendment 2).** ``limit`` (0 = unlimited, matching the
CLI's pre-existing ``--limit 0`` convention from ``athenaeum people``) plus
an opaque continuation cursor. Ordering is stable under pagination: results
are always sorted primarily by the caller-named ``sort_key`` (descending by
default) and secondarily — as the documented deterministic tiebreak — by
``uid`` ascending, regardless of the primary direction. The cursor encodes
the last-returned item's sort position; resuming re-derives the full
candidate/predicate/sort computation and skips forward, so it is a
best-effort continuation over a live corpus (like any cursor that is not a
frozen snapshot), not a transactionally consistent view.
"""

from __future__ import annotations

import base64
import contextlib
import json
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from athenaeum.config import resolve_index_globs
from athenaeum.entity_schema import resolve_entity_classes
from athenaeum.models import parse_frontmatter, resolve_page_type
from athenaeum.page_relations import is_hidden_split_child
from athenaeum.raw_access import raw_files_shown
from athenaeum.request_context import internal_listing
from athenaeum.search import FTS5_TOOL_LOCK_WAIT_SEC, FTS5Backend, IndexBusy
from athenaeum.shown_text import uncompiled_view
from athenaeum.storage import (
    BackendKeyError,
    IndexedRoot,
    as_indexed_surface,
    dir_view,
    local,
    refused_locations,
    scan_checks,
    tellable_name,
)

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: Default row limit when the caller doesn't specify one (matches
#: ``athenaeum people``'s ``--limit`` default). ``0`` means unlimited,
#: matching that same command's ``--limit 0`` convention (AC amendment 2).
DEFAULT_LIMIT = 50

#: The three field-predicate kinds every AC test covers directly. ``ne``
#: (not-equal) is not a fourth independent kind — it is ``eq`` with
#: ``FieldPredicate.negate=True`` — but is accepted as a kind token at the
#: CLI/MCP parsing boundary for the ergonomic shape amendment 1's own example
#: uses (``do_not_email != true``).
PREDICATE_KINDS: tuple[str, ...] = ("eq", "substring", "regex")

#: Field names gated behind ``include_sensitive=True`` (AC amendment 1): an exact-name
#: set plus a prefix set (``google_contact``, ``google_contact_kromatic``, ...
#: are all durable-identifier fields sharing this one prefix). Checked at the
#: API boundary before any candidate is read, so a caller that forgets the
#: flag gets a loud, immediate error rather than a field that is silently
#: absent from every hit. Empty on purpose (athenaeum#1122 ungated
#: ``do_not_email``, its last member) — kept, rather than deleted, as the
#: honest declaration that the exact-name gate mechanism still exists and is
#: simply unpopulated today; see the "PII-gated fields" section below for
#: why nothing currently belongs here.
_PII_GATED_EXACT_FIELDS: frozenset[str] = frozenset()
_PII_GATED_FIELD_PREFIXES: tuple[str, ...] = ("google_contact",)


def is_pii_gated_field(field_name: str) -> bool:
    """True iff *field_name* requires ``include_sensitive=True`` to predicate/select on."""
    if field_name in _PII_GATED_EXACT_FIELDS:
        return True
    return any(field_name.startswith(p) for p in _PII_GATED_FIELD_PREFIXES)


@dataclass(frozen=True)
class FieldPredicate:
    """One field predicate: match *value* against a named field, or an
    ordered list of FALLBACK fields (AC: "an ordered list of fallback
    fields" — the shape ``athenaeum people --company`` uses across
    ``current_company`` / ``linkedin_company_at_connect``, generalized).

    ``fields`` is tried in order and the predicate matches if ANY of them
    matches (OR across fallback fields) — the "person-specific OR behaviour
    expressible generically" the AC asks for. Multiple ``FieldPredicate``
    instances passed to :func:`enumerate_entities` are combined with AND.
    """

    fields: tuple[str, ...]
    kind: str  # one of PREDICATE_KINDS
    value: str
    negate: bool = False

    def __post_init__(self) -> None:
        if not self.fields:
            raise ValueError("FieldPredicate.fields must be non-empty")
        if self.kind not in PREDICATE_KINDS:
            raise ValueError(
                f"Unknown predicate kind {self.kind!r}; expected one of {PREDICATE_KINDS}"
            )
        if self.kind == "regex":
            try:
                re.compile(self.value)
            except re.error as exc:
                raise ValueError(f"Invalid regex {self.value!r}: {exc}") from exc


def predicate_from_dict(raw: dict[str, Any]) -> FieldPredicate:
    """Build a :class:`FieldPredicate` from a JSON-shaped dict.

    The MCP ``enumerate_entities`` tool's wire shape for one predicate:
    ``{"fields": [...] | "field-name", "kind": "eq"|"ne"|"substring"|"regex",
    "value": "..."}`` — ``fields`` accepts either a bare string (single
    field, the common case) or a list (the ordered fallback-field shape).
    ``kind: "ne"`` is the same ergonomic negated-``eq`` convenience the CLI's
    ``--where ...:ne:...`` accepts (see ``_cmd_enumerate._parse_where``) —
    kept in sync deliberately so the two surfaces never drift.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"Predicate must be an object, got {type(raw).__name__}")
    fields_raw = raw.get("fields")
    if isinstance(fields_raw, str):
        fields: tuple[str, ...] = (fields_raw,)
    elif isinstance(fields_raw, list) and fields_raw:
        fields = tuple(str(f) for f in fields_raw)
    else:
        raise ValueError(
            f"Predicate 'fields' must be a non-empty string or list, got {fields_raw!r}"
        )
    kind = str(raw.get("kind", "")).strip().lower()
    negate = bool(raw.get("negate", False))
    if kind == "ne":
        kind = "eq"
        negate = True
    if "value" not in raw:
        raise ValueError("Predicate is missing required key 'value'")
    return FieldPredicate(fields=fields, kind=kind, value=str(raw["value"]), negate=negate)


@dataclass(frozen=True)
class EnumerationResult:
    """The return shape of :func:`enumerate_entities`."""

    hits: tuple[dict[str, Any], ...]
    next_cursor: str | None
    #: Populated (non-empty) only when ``entity_type`` was NOT one of this
    #: deployment's declared/observed classes (AC 4) — the "escalate rather
    #: than reject" list of classes this deployment DOES have. Empty on
    #: every ordinary (recognized-type) call, including one with zero hits.
    known_classes: tuple[str, ...] = ()


def _coerce_field_values(raw: object) -> list[str]:
    """Flatten a frontmatter value (scalar, bool, or list) to string tokens."""
    if raw is None:
        return []
    if isinstance(raw, bool):
        return ["true" if raw else "false"]
    if isinstance(raw, list):
        out: list[str] = []
        for v in raw:
            if isinstance(v, bool):
                out.append("true" if v else "false")
            else:
                s = str(v).strip()
                if s:
                    out.append(s)
        return out
    s = str(raw).strip()
    return [s] if s else []


def _value_matches(value: str, kind: str, needle: str) -> bool:
    """Single-value/single-kind match. Exact and substring are
    case-insensitive (regex is explicitly case-insensitive per the AC;
    exact/substring follow the same lenient convention so a boolean-ish
    frontmatter scalar like ``do_not_email: true`` matches a predicate value
    of ``"True"``/``"true"`` interchangeably)."""
    if kind == "eq":
        return value.lower() == needle.lower()
    if kind == "substring":
        return needle.lower() in value.lower()
    if kind == "regex":
        return re.search(needle, value, re.IGNORECASE) is not None
    # pragma: no cover — guarded by FieldPredicate.__post_init__
    raise ValueError(f"Unknown predicate kind: {kind}")


def _predicate_matches(meta: dict[str, object], predicate: FieldPredicate) -> bool:
    """True iff *meta* satisfies one predicate (OR across its fallback fields)."""
    matched = False
    for fname in predicate.fields:
        values = _coerce_field_values(meta.get(fname))
        if any(_value_matches(v, predicate.kind, predicate.value) for v in values):
            matched = True
            break
    return (not matched) if predicate.negate else matched


def _sort_value(meta: dict[str, object], sort_key: str) -> tuple[int, float, str]:
    """Canonical, universally-comparable sort key for one page.

    A raw frontmatter value that parses as a float sorts numerically
    (category 1); everything else — including a missing/empty value —
    sorts as its lowercased string form (category 0, empty string for
    missing). Documented deterministic behavior: mixing numeric-looking and
    non-numeric values for the same ``sort_key`` across a class's pages is
    an authoring inconsistency, not a crash — the two categories simply
    sort as distinct groups.
    """
    raw = meta.get(sort_key)
    if raw is None:
        return (0, 0.0, "")
    if isinstance(raw, bool):
        return (0, 0.0, "true" if raw else "false")
    if isinstance(raw, (int, float)):
        return (1, float(raw), "")
    text = str(raw).strip()
    if not text:
        return (0, 0.0, "")
    try:
        return (1, float(text), "")
    except ValueError:
        return (0, 0.0, text.lower())


def _resolve_candidate_path(
    filename: str,
    store: StorageFacade,
    indexed_roots: Sequence[IndexedRoot],
    location: str | None = None,
) -> tuple[Path, str] | None:
    """Resolve an FTS5-indexed filename back to ``(root, name under root)``.

    Mirrors :func:`athenaeum.recall_service.resolve_hit_path`'s two indexed
    filename shapes (bare wiki entry vs. ``<root_name>/<relpath>``) —
    duplicated rather than imported: the copy dates from when that function
    lived in ``mcp_server``, which imports this module. Kept intentionally
    tiny so the two stay easy to keep in sync by inspection.
    """
    wiki_dir = store.directory("wiki", location=location)
    if "/" not in filename:
        return wiki_dir, filename
    root_name, _, rel = filename.partition("/")
    for item in indexed_roots:
        surface = as_indexed_surface(item)
        if surface.prefix == root_name:
            return surface.root, rel
    return None


def _json_safe(value: object) -> object:
    """Coerce an arbitrary frontmatter value to a JSON-serializable shape."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return str(value)


def _encode_cursor(
    *,
    entity_type: str,
    sort_key: str,
    descending: bool,
    sort_tuple: tuple[int, float, str],
    uid: str,
) -> str:
    payload = {
        "entity_type": entity_type,
        "sort_key": sort_key,
        "descending": descending,
        "sort_tuple": list(sort_tuple),
        "uid": uid,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str) -> dict[str, Any]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        # Any malformed cursor (bad base64, bad JSON, ...) is a caller error;
        # re-raised as ValueError below, so BLE001 does not flag this site.
        raise ValueError(f"Malformed enumeration cursor: {cursor!r}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Malformed enumeration cursor: {cursor!r}")
    return payload


def enumerate_entities(
    store: StorageFacade,
    cache_dir: Path,
    *,
    entity_type: str,
    predicates: Sequence[FieldPredicate] = (),
    sort_key: str = "name",
    descending: bool = True,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    fields: Sequence[str] = (),
    with_pii: bool = False,
    indexed_roots: Sequence[IndexedRoot] | None = None,
    config: dict[str, Any] | None = None,
    known_classes: Collection[str] | None = None,
    include_split: bool = False,
    location: str | None = None,
    shown_as: Callable[[Any], Any] | None = None,
    private_notes: bool = True,
) -> EnumerationResult:
    """Return every ``entity_type`` page matching *predicates*, paginated.

    See the module docstring for the full contract (backend, field-name
    scoping, PII gating, pagination). Never raises for an
    unrecognized ``entity_type`` (AC 4) or an empty match — it raises
    :class:`ValueError` only for a genuine caller error: a PII-gated field
    referenced without ``include_sensitive=True``, or a cursor that does not belong
    to this exact ``(entity_type, sort_key, descending)`` triple.

    Args:
        store: The store whose wiki is enumerated.
        location: The store location (a surface) holding the wiki; ``None`` is the
            store's default wiki.
        cache_dir: Search index cache directory (the FTS5 index is built/
            refreshed here — same directory ``recall``/``reindex`` use).
        entity_type: The declared entity class to enumerate (a page's
            ``type:``). Required — there is no "enumerate everything" mode;
            see the issue's "no proliferating typed interfaces" motivation
            for why type is a parameter, not an omittable one.
        predicates: Field predicates, AND-combined. Empty means "every page
            of this type" (AC 1's base case).
        sort_key: Frontmatter field name to sort by. Default ``"name"``.
        descending: Sort direction (default ``True`` per the AC). Ties are
            always broken by ``uid`` ascending, regardless of direction.
        limit: Max rows to return. ``0`` = unlimited (AC amendment 2, same
            convention as ``athenaeum people --limit 0``). Default
            :data:`DEFAULT_LIMIT`.
        cursor: Opaque continuation token from a prior call's
            ``next_cursor``. ``None`` starts from the beginning.
        fields: Additional declared field names to include per hit, beyond
            the always-present ``uid``/``type``/``name`` (AC amendment 1).
            A requested field absent from a page's frontmatter is included
            with value ``None`` — never silently dropped — so the output
            shape is stable across hits.
        with_pii: Required to reference a PII-gated field name
            (:func:`is_pii_gated_field`) as either a predicate field or a
            requested output field (AC amendment 1). Default ``False``.
        indexed_roots: Additional intake roots indexed alongside the wiki.
        config: Resolved ``athenaeum.yaml``, forwarded to the FTS5 index
            build.
        known_classes: Pre-computed declared/observed class name set. When
            ``None`` (the CLI's usage — a one-shot process), this function
            computes it via :func:`athenaeum.entity_schema.resolve_entity_classes`.
            The MCP server passes its OWN once-per-process-computed set
            (mirroring how ``recall``'s dynamic type description is computed
            once at ``create_server`` time, never per call) rather than
            paying a full corpus scan on every tool call.
        include_split: Issue athenaeum#2538 (AC7): a page whose relation is
            ``via: split`` (created by the oversize-page-split machinery,
            :func:`athenaeum.page_relations.is_hidden_split_child`) is
            EXCLUDED by default -- it inherits its parent's type, so
            without this filter a listing of e.g. every company would
            include every company's split-created sub-pages. Pages
            attached under a parent via ``attach``/``fold``/``manual`` are
            real entities of their own type and are ALWAYS listed,
            regardless of this flag. Default ``False`` (excluded); pass
            ``True`` to include them.
    """
    wiki_dir = store.directory("wiki", location=location)
    indexed_roots_list = list(indexed_roots or [])

    all_predicate_fields = [f for p in predicates for f in p.fields]
    gated_requested = [f for f in (*all_predicate_fields, *fields) if is_pii_gated_field(f)]
    if gated_requested and not with_pii:
        raise ValueError(
            "Field(s) "
            f"{sorted(set(gated_requested))} require include_sensitive=True to use as a "
            "predicate or requested output field (issue athenaeum#965 AC amendment 1)."
        )

    if known_classes is None:
        known_classes = {
            c.name for c in resolve_entity_classes(store, location=location)
        }
    if entity_type not in known_classes:
        return EnumerationResult(
            hits=(), next_cursor=None, known_classes=tuple(sorted(known_classes))
        )

    if not local.probe(wiki_dir).is_dir:
        return EnumerationResult(hits=(), next_cursor=None)

    # Issue athenaeum#965 (AC amendment 3): read the converged filterable-metadata
    # store athenaeum#964 built. Ensure it is current (cheap incremental build —
    # the same manifest-diff machinery `recall`/`reindex` already use),
    # then narrow to this type's candidates with a plain indexed WHERE — never
    # FTS5 MATCH/ranking.
    backend = FTS5Backend()
    include_globs, exclude_globs = resolve_index_globs(config)
    try:
        # The index is every caller's. Refreshed as one who may not read a location, it
        # would lose that location's pages; the pages themselves are read below as the
        # caller.
        refused = refused_locations(store, indexed_roots_list, location=location)
        # A build over raw notes reads the relevance policy from the wiki
        # (athenaeum#4492), so a caller refused that is refused the build too.
        has_notes = any(as_indexed_surface(item).intake for item in indexed_roots_list)
        if has_notes and store.read_refusal(location) is not None:
            refused = refused | {location or "wiki"}
        with internal_listing() if refused else contextlib.nullcontext():
            backend.build_index(
                store,
                cache_dir,
                location=location,
                indexed_roots=indexed_roots_list,
                include_globs=include_globs,
                exclude_globs=exclude_globs,
                config=config,
                lock_wait=FTS5_TOOL_LOCK_WAIT_SEC,
            )
    except IndexBusy as exc:
        # A listing that may lack pages must not pass for a complete one.
        raise ValueError(f"the listing is not available: {exc}") from exc
    candidate_filenames = backend.candidates_by_type(cache_dir, entity_type)
    # Issue athenaeum#3321: an entity page does not expire from enumeration.
    # The index drops a page whose ``valid_until`` is past (recall's
    # athenaeum#308 validity window), but on a company or person page that
    # date usually marks when a RELATIONSHIP ended, and an ended relationship
    # is still a fact a listing must return. Those pages, and the ones the
    # recall globs leave out of the index (athenaeum#4447), come from a
    # second, read-only pass over just the files the index leaves out.
    indexed_candidates = set(candidate_filenames)
    candidate_filenames = candidate_filenames + [
        name
        for name in backend.expired_candidates_by_type(
            store,
            cache_dir,
            entity_type,
            wiki_location=location,
            indexed_roots=indexed_roots_list,
            config=config,
        )
        if name not in indexed_candidates
    ]

    scored: list[tuple[tuple[int, float, str], str, dict[str, Any]]] = []
    # One decision per location for the scan; the pages returned are read again below.
    once: dict[Any, Any] = {}
    found_at: dict[int, tuple[Path, str]] = {}
    raw_shown = raw_files_shown(
        store, config, indexed_roots_list, private_notes=private_notes, cache_dir=cache_dir
    )
    intake = {s.prefix for s in map(as_indexed_surface, indexed_roots_list) if s.intake}
    tellable = tellable_name(config)
    for filename in candidate_filenames:
        if raw_shown is not None and not raw_shown(filename):
            continue
        located = _resolve_candidate_path(filename, store, indexed_roots_list, location)
        if located is None:
            continue
        try:
            with scan_checks(once):
                raw = dir_view(located[0]).pages.read(located[1])
            if raw is None:
                continue
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError, BackendKeyError, local.LocalRefusal):
            continue
        meta, _body = parse_frontmatter(text)
        if not meta:
            continue
        if shown_as is not None:
            if filename.partition("/")[0] in intake and "/" in filename:
                if not (tellable(filename) and tellable(str(meta.get("uid") or ""))):
                    continue  # what it is called by cannot be told
                meta = uncompiled_view(shown_as, config)(meta)
            else:
                meta = shown_as(meta)
        if resolve_page_type(meta) != entity_type:
            # Defensive: a stale index entry (schema-version mismatch window,
            # concurrent edit) should never leak a wrong-typed hit.
            continue
        # Issue athenaeum#2538 (AC7): a split-created sub-page is excluded by
        # default -- it inherits its parent's type, so without this a
        # listing of e.g. every company would include every company's
        # sub-pages. Checked via the ONE relation reader
        # (`page_relations.is_hidden_split_child`), never a second
        # "has a parent" guess -- attach/fold/manual children stay listed.
        if not include_split and is_hidden_split_child(meta):
            continue
        if not all(_predicate_matches(meta, p) for p in predicates):
            continue
        uid = str(meta.get("uid") or "").strip()
        if not uid:
            # Every hit must carry a uid (AC: "so a caller can call read_entity
            # without parsing the filename") — a page with none cannot satisfy
            # that contract, so it is excluded rather than returned incomplete.
            continue
        name = str(meta.get("name") or PurePosixPath(located[1]).stem)
        hit: dict[str, Any] = {"uid": uid, "type": entity_type, "name": name}
        for f in fields:
            hit[f] = _json_safe(meta.get(f))
        found_at[id(hit)] = located
        scored.append((_sort_value(meta, sort_key), uid, hit))

    # Stable double sort: uid-ascending baseline, then the primary key —
    # Python's sort is stable, so ties on the primary key retain their
    # uid-ascending relative order regardless of `descending` (the
    # documented deterministic tiebreak, AC amendment 2).
    scored.sort(key=lambda row: row[1])
    scored.sort(key=lambda row: row[0], reverse=descending)

    start = 0
    if cursor is not None:
        payload = _decode_cursor(cursor)
        if (
            payload.get("entity_type") != entity_type
            or payload.get("sort_key") != sort_key
            or payload.get("descending") != descending
        ):
            raise ValueError(
                "Cursor does not match this call's (entity_type, sort_key, "
                "descending) — resume with the identical query shape."
            )
        cursor_key = (tuple(payload.get("sort_tuple", [])), payload.get("uid"))
        for idx, (sort_tuple, uid, _hit) in enumerate(scored):
            if (tuple(sort_tuple), uid) == cursor_key:
                start = idx + 1
                break
        else:
            # Stale cursor (referenced row no longer matches, or the corpus
            # changed) — best-effort resume from the start rather than
            # raising; pagination here is not a frozen snapshot.
            start = 0

    remaining = scored[start:]
    if limit and limit > 0:
        page = remaining[:limit]
        has_more = len(remaining) > limit
    else:
        page = remaining
        has_more = False

    # Each page handed back is read on its own, so it is checked and recorded as one.
    for _st, _uid, hit in page:
        root, name = found_at[id(hit)]
        dir_view(root).pages.read(name)

    next_cursor = None
    if has_more and page:
        last_sort_tuple, last_uid, _hit = page[-1]
        next_cursor = _encode_cursor(
            entity_type=entity_type,
            sort_key=sort_key,
            descending=descending,
            sort_tuple=last_sort_tuple,
            uid=last_uid,
        )

    return EnumerationResult(
        hits=tuple(hit for _st, _uid, hit in page),
        next_cursor=next_cursor,
    )
