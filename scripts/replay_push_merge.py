#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Offline replay of the per-turn push merge: baseline arm vs fused arm (athenaeum#3791).

Runs two ways of merging the push's two search legs over the same frozen input
rows and reports which pages each arm would push. It calls no language model
(the query terms are recorded in the input, never extracted) and writes only
under ``--out``.

Usage::

    python scripts/replay_push_merge.py --rows rows.jsonl --index <cache-dir> --out <out-dir>
    python scripts/replay_push_merge.py build-rows --ledger <_push_records.jsonl> \\
        --index <cache-dir> --out rows.jsonl

The second form is the row builder (see "Building rows" below).

``--index`` is the search-index directory the push reads: it holds
``wiki-index.db`` (FTS5) and, for the vector leg, ``wiki-vectors/``. Both are
opened for reading only. ``--out`` is a directory made by the run; it receives
``rows.jsonl`` (one result per input row) and ``summary.json``. The run
refuses an ``--out`` inside the index directory.

Optional flags: ``--fts5-floor`` / ``--vector-floor`` set the relevance floors
both arms apply (BM25 rank and cosine distance, as in
``recall.relevance_floor.push``); unset, the floors come from the same
resolver the live push uses, and ``summary.json`` records the values used.
``--allow-missing-vector`` lets the run proceed with no ``wiki-vectors/``
directory; without it the run stops, because both arms would then silently be
FTS5-only. ``--wiki <dir>`` gives the replay the wiki directory the live push
reads for parent names (see "Compared with the deployed push"); ``--diagnose-misses`` explains
each delivered page the baseline does not push again (see "Miss reasons").

Input format
------------

One JSON object per line (UTF-8). Fields:

``id`` (string, required)
    Row identifier, copied to the output. Must be unique in the file.
``prompt`` (string, required)
    The prompt text. The variant arm queries the vector leg with this.
``terms`` (list of strings, required)
    The query terms the live push recorded for the turn. The FTS5 query is
    built from them in both arms, and the baseline arm builds its vector
    query from them joined by a space. A row with no terms queries nothing
    in either arm, as the live push does.
``seen`` (list of strings, optional)
    Pages already pushed earlier in the session. Both arms exclude them from
    both legs.
``delivered`` (list of strings, optional)
    Pages the real push delivered for this turn. Used only for the summary's
    "baseline re-push" share and the miss reasons.

``seen`` and ``delivered`` take page uids, index filenames, or filenames with a
subdirectory. An index filename is exactly the value in the ``filename`` column
of the ``wiki`` table in ``wiki-index.db``, which is what ``pages`` in the
output holds too (a page in a subdirectory keeps its subdirectory, for example
``notes/field-guide.md``). A uid is the 8- or 16-hex prefix of an entity's
filename, which is what the push ledger records for such a page (see
``push_metrics.opaque_push_id_from_filename``). Every id is resolved to an
index filename before the replay, as under "Building rows"; one that resolves
to no page, or to more than one, is kept as given, counted in ``summary.json``
and, for ``delivered``, listed on its row.

Building rows
-------------

``build-rows`` turns push-ledger rows into input rows. It keeps each non-skip
row that has both ``query_terms`` and pushed ``items``, takes ``terms`` from
``query_terms`` and ``delivered`` from the item ids, and builds ``seen`` from
the item ids of the session's earlier rows (only rows whose ``source`` is in
``--seen-sources``, default ``sidecar``, the one writer that feeds the live
session seen-list; add ``recall`` for explicit recall calls, whose rows carry
no ``source``). ``prompt`` is written empty, for the measurement step to fill.
``--limit N`` keeps the N most recent rows (``seen`` still counts the whole
session). Row ids are ordinals; no session id is written.

Ids resolve against the ``filename`` column of the index named by ``--index``
(no wiki directory is read): an id equal to an indexed filename stays as it is;
an id without ``/`` that equals the text before the first ``-`` of exactly one
indexed filename's basename (a uid prefix, or a whole uid) becomes that
filename. An id that matches nothing (``unresolved``) or more than one filename
(``ambiguous``) is written through unchanged and counted, so the replay later
reports it as absent from the index. The counts per status, for ``delivered``
and ``seen``, are printed as JSON on stdout.

Arms
----

Both arms fetch each leg to the live push's candidate window
(``max(CANDIDATE_WINDOW, 7)``), drop candidates under the same relevance
floors, then deduplicate, cap at 7 pages and pack greedily into the 1,200
token budget, using the helpers in ``athenaeum.context``.

``baseline``
    FTS5 hits first, then vector hits, deduplicated; the vector query is the
    recorded terms joined by a space (the order ``build_context`` uses).
``variant``
    The two floored legs merged with ``athenaeum.search.reciprocal_rank_fusion``
    at the shipped hybrid-recall settings, which ``mcp_server`` passes at its
    hybrid dispatch: vector as ``primary``, FTS5 as ``secondary``,
    ``k`` = ``RECALL_HYBRID_K_DEFAULT`` (60), ``secondary_weight`` =
    ``RECALL_HYBRID_FTS5_WEIGHT_DEFAULT`` (1.0), ``guard_rank`` =
    ``RECALL_HYBRID_GUARD_RANK_DEFAULT`` (1; the function's own default is 0,
    so it is passed explicitly). The vector query is the prompt text. Nothing
    else differs.

Compared with the deployed push (``build_context_for_turn`` through
``claude_code_adapter``): the candidate window (``max(CANDIDATE_WINDOW, n)``),
the floors (``_resolve_push_relevance_floor(None)``, as the adapter passes no
config), the seen exclusion inside each leg's query, the term-joined vector
query, the cap (7) and the token budget match. Parent names do not: the live
push puts a page's parent name in its bullet before the cap and the budget, so
a bullet costs more tokens than the bare one. Pass ``--wiki`` to replay that;
without it bullets carry no parent name and a budget cut can differ. The live
push queries the vector leg only when the deployment's search backend is
``vector``; this replay always queries it, so run it against a deployment whose
backend is ``vector``.

Not replayed: the top-hit excerpt and the linked neighbour block, which come
after the merge and decide nothing in it. A push's token count is the preamble
plus the packed bullets, and 0 when no page is pushed.

Miss reasons
------------

``--diagnose-misses`` records, for each ``delivered`` page the baseline does
not push again, the first pipeline stage that lost it. The names are fixed and
machine-readable. ``excluded_by_seen`` is a seen-list difference. The next four
are *ranking* misses (a leg returned the page or matches it, and it was lost);
the last two are *extraction* misses (neither leg returned it):

``excluded_by_seen``
    The page is in the row's ``seen`` list, so both legs skip it.
``cut_by_budget``
    It passed the floor and the cap, and the token budget skipped it.
``cut_by_cap``
    It passed the floor but ranked below the 7-page cap.
``below_floor``
    A leg returned it inside the candidate window and the floor dropped it.
``outside_window``
    A leg matches it, but only below the candidate window.
``absent_from_index``
    The page is not in the index at all (removed, renamed or never indexed).
``not_matched``
    It is in the index and neither leg matches it for the recorded terms.

The page is charged to the furthest stage it reached in either leg. Counts per
reason are in ``summary.json`` under ``delivered.miss_reasons``; they plus
``pushed_again_by_baseline`` add up to ``pages``. Each result row gets
``delivered_miss_reasons`` (page to reason). The deep look-up behind
``outside_window`` and ``not_matched`` fetches each leg to ``DEEP_WINDOW``
results.

Output
------

``rows.jsonl``: per input row, ``id``; per arm (``baseline``, ``variant``)
``pages`` (filenames, in push order) and ``tokens``; ``baseline_only`` and
``variant_only`` (pages only one arm pushed); ``vector_leg`` per arm
(``vector``, ``fts5-fallback`` when the vector query was answered from FTS5
because chromadb is missing, or ``no-hits``); and, when the row has
``delivered``, ``delivered_repushed_by_baseline`` and ``delivered_unresolved``.
Prompts and page text are never written.

``summary.json``: row count, per-arm mean tokens and mean pages per push, the
total pages reached by only one arm, the delivered-page share the baseline
pushes again (pooled over rows with ``delivered``), the floors and the
fusion settings used, how many rows each vector-leg status covers, and under
``id_resolution`` how the ``delivered`` and ``seen`` ids resolved.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from athenaeum import context as ctx
from athenaeum.recall_settings import (
    RECALL_HYBRID_FTS5_WEIGHT_DEFAULT,
    RECALL_HYBRID_GUARD_RANK_DEFAULT,
    RECALL_HYBRID_K_DEFAULT,
)
from athenaeum.search import reciprocal_rank_fusion

#: The push's page cap and token budget (the issue fixes both for both arms).
PAGE_CAP = 7
TOKEN_BUDGET = ctx.DEFAULT_BUDGET_TOKENS

FUSION_SETTINGS: dict[str, Any] = {
    "k": RECALL_HYBRID_K_DEFAULT,
    "secondary_weight": RECALL_HYBRID_FTS5_WEIGHT_DEFAULT,
    "guard_rank": RECALL_HYBRID_GUARD_RANK_DEFAULT,
}

ARMS = ("baseline", "variant")

#: How far each leg is fetched to tell "outside the window" from "not matched".
DEEP_WINDOW = 1000

#: Miss reasons (see the module docstring). Ranking misses were returned by a
#: leg (or matched past its window) and then lost; extraction misses were never
#: returned by either leg; the seen list is neither.
MISS_EXCLUDED_BY_SEEN = "excluded_by_seen"
MISS_CUT_BY_BUDGET = "cut_by_budget"
MISS_CUT_BY_CAP = "cut_by_cap"
MISS_BELOW_FLOOR = "below_floor"
MISS_OUTSIDE_WINDOW = "outside_window"
MISS_ABSENT_FROM_INDEX = "absent_from_index"
MISS_NOT_MATCHED = "not_matched"
RANKING_MISS_REASONS = (
    MISS_CUT_BY_BUDGET,
    MISS_CUT_BY_CAP,
    MISS_BELOW_FLOOR,
    MISS_OUTSIDE_WINDOW,
)
EXTRACTION_MISS_REASONS = (MISS_ABSENT_FROM_INDEX, MISS_NOT_MATCHED)
MISS_REASONS = (MISS_EXCLUDED_BY_SEEN, *RANKING_MISS_REASONS, *EXTRACTION_MISS_REASONS)


@dataclasses.dataclass(frozen=True)
class Row:
    id: str
    prompt: str
    terms: tuple[str, ...]
    seen: frozenset[str]
    delivered: tuple[str, ...] | None


def _str_list(obj: Mapping[str, Any], key: str, where: str, *, required: bool) -> list[str] | None:
    if key not in obj:
        if required:
            raise ValueError(f"{where}: missing required field {key!r}")
        return None
    value = obj[key]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{where}: field {key!r} must be a list of strings")
    return value


def parse_rows(lines: Sequence[str]) -> list[Row]:
    """Parse the JSONL input; raises ``ValueError`` naming the line on a bad row."""
    rows: list[Row] = []
    ids: set[str] = set()
    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        where = f"line {lineno}"
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{where}: not valid JSON ({exc.msg})") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"{where}: row must be a JSON object")
        row_id, prompt = obj.get("id"), obj.get("prompt")
        if not isinstance(row_id, str) or not row_id:
            raise ValueError(f"{where}: field 'id' must be a non-empty string")
        if not isinstance(prompt, str):
            raise ValueError(f"{where}: field 'prompt' must be a string")
        if row_id in ids:
            raise ValueError(f"{where}: duplicate id {row_id!r}")
        ids.add(row_id)
        terms = _str_list(obj, "terms", where, required=True) or []
        seen = _str_list(obj, "seen", where, required=False) or []
        delivered = _str_list(obj, "delivered", where, required=False)
        rows.append(
            Row(
                row_id,
                prompt,
                tuple(terms),
                frozenset(seen),
                tuple(delivered) if delivered is not None else None,
            )
        )
    return rows


def _pack(
    candidates: list[ctx.Candidate], wiki_root: Path | None = None
) -> tuple[list[ctx.Candidate], int, list[ctx.Candidate]]:
    """Dedupe, cap and budget-pack one arm's merged order.

    Returns the packed pages, their token count and the deduplicated merge
    (before the cap). With *wiki_root*, parent names are put in the bullets
    before the cap and budget, as the live push does.
    """
    merged = ctx._dedupe(candidates)
    ctx._resolve_parent_names(merged, wiki_root)
    capped = ctx._apply_cap(merged, PAGE_CAP, {})
    packed = ctx._apply_budget(capped, TOKEN_BUDGET, ctx.PREAMBLE, {})
    tokens = ctx.estimate_tokens(ctx.PREAMBLE) + sum(c.token_cost for c in packed) if packed else 0
    return packed, tokens, merged


def fuse_candidates(
    vector: list[ctx.Candidate], fts5: list[ctx.Candidate], *, n: int
) -> list[ctx.Candidate]:
    """Merge the two legs with ``reciprocal_rank_fusion``, keeping candidate metadata.

    The fusion function sees ``(filename, name, score)`` tuples; the result is
    mapped back to the ``Candidate`` objects (FTS5's first, as the baseline's
    dedupe does) so budget packing sees the same bullets.
    """

    def tup(c: ctx.Candidate) -> tuple[str, str, float]:
        return (c.filename, c.name, c.floor_score if c.floor_score is not None else 0.0)

    by_name: dict[str, ctx.Candidate] = {}
    for c in [*vector, *fts5]:  # a page in both legs keeps its FTS5 candidate
        by_name[c.filename] = c
    fused = reciprocal_rank_fusion(
        [tup(c) for c in vector if c.filename],
        [tup(c) for c in fts5 if c.filename],
        n=n,
        **FUSION_SETTINGS,
    )
    return [dataclasses.replace(by_name[fn]) for fn, _name, _score in fused]


def _leg_status(vector: list[ctx.Candidate]) -> str:
    if not vector:
        return "no-hits"
    return "fts5-fallback" if all(c.floor_backend == "fts5" for c in vector) else "vector"


def replay_row(
    row: Row,
    *,
    cache_dir: Path,
    floors: Mapping[str, float | None] | None,
    wiki_root: Path | None = None,
    diagnose: bool = False,
) -> dict[str, Any]:
    """Run both arms on one row and return its result dict (no prompt text)."""
    window = max(ctx.CANDIDATE_WINDOW, PAGE_CAP)
    fts5: list[ctx.Candidate] = []
    vec_baseline: list[ctx.Candidate] = []
    vec_variant: list[ctx.Candidate] = []
    deep: set[str] = set()
    indexed: set[str] = set()
    if row.terms:
        conn = ctx._open_ro(cache_dir)
        try:
            schema = ctx._probe_schema(conn)
            fts5 = ctx._query_fts5(
                conn, schema, ctx.build_fts_query(list(row.terms)), n=window, exclude=row.seen
            )
            vec_baseline = ctx._query_vector(
                cache_dir,
                " ".join(row.terms) or row.prompt,
                n=window,
                exclude=row.seen,
                conn=conn,
                schema=schema,
            )
            vec_variant = ctx._query_vector(
                cache_dir, row.prompt, n=window, exclude=row.seen, conn=conn, schema=schema
            )
            if diagnose and row.delivered:
                deep = _deep_matches(conn, schema, cache_dir, row)
        finally:
            conn.close()

    def floored(cands: list[ctx.Candidate]) -> list[ctx.Candidate]:
        if floors is None:
            return cands
        return ctx._apply_relevance_floor(cands, floors)

    in_window = {c.filename for c in [*fts5, *vec_baseline]}
    fts5 = floored(fts5)
    vec_baseline = floored(vec_baseline)
    vec_variant = floored(vec_variant)

    base_packed, base_tokens, base_merged = _pack(
        [dataclasses.replace(c) for c in fts5] + [dataclasses.replace(c) for c in vec_baseline],
        wiki_root,
    )
    var_packed, var_tokens, _ = _pack(fuse_candidates(vec_variant, fts5, n=window), wiki_root)

    base_pages = [c.filename for c in base_packed]
    var_pages = [c.filename for c in var_packed]
    result: dict[str, Any] = {
        "id": row.id,
        "baseline": {
            "pages": base_pages,
            "tokens": base_tokens,
            "vector_leg": _leg_status(vec_baseline),
        },
        "variant": {
            "pages": var_pages,
            "tokens": var_tokens,
            "vector_leg": _leg_status(vec_variant),
        },
        "baseline_only": [p for p in base_pages if p not in var_pages],
        "variant_only": [p for p in var_pages if p not in base_pages],
    }
    if row.delivered is not None:
        result["delivered_repushed_by_baseline"] = [p for p in row.delivered if p in base_pages]
        if diagnose:
            if row.delivered:
                indexed = _indexed_filenames(cache_dir, row.delivered)
            result["delivered_miss_reasons"] = {
                p: _miss_reason(
                    p,
                    row=row,
                    merged=[c.filename for c in base_merged],
                    in_window=in_window,
                    deep=deep,
                    indexed=indexed,
                )
                for p in row.delivered
                if p not in base_pages
            }
    return result


def _deep_matches(conn: sqlite3.Connection, schema: Any, cache_dir: Path, row: Row) -> set[str]:
    """Every page either baseline leg matches for the row's terms, to ``DEEP_WINDOW``."""
    fts5 = ctx._query_fts5(
        conn, schema, ctx.build_fts_query(list(row.terms)), n=DEEP_WINDOW, exclude=row.seen
    )
    vec = ctx._query_vector(
        cache_dir,
        " ".join(row.terms) or row.prompt,
        n=DEEP_WINDOW,
        exclude=row.seen,
        conn=None,
        schema=None,
    )
    return {c.filename for c in [*fts5, *vec]}


def _indexed_filenames(cache_dir: Path, filenames: Sequence[str]) -> set[str]:
    """Those of *filenames* that are in the index's ``filename`` column."""
    conn = ctx._open_ro(cache_dir)
    try:
        marks = ",".join("?" for _ in filenames)
        rows = conn.execute(
            f"SELECT filename FROM wiki WHERE filename IN ({marks})", list(filenames)
        ).fetchall()
    finally:
        conn.close()
    return {r[0] for r in rows}


def _miss_reason(
    page: str,
    *,
    row: Row,
    merged: Sequence[str],
    in_window: set[str],
    deep: set[str],
    indexed: set[str],
) -> str:
    """Why the baseline did not push *page* again: the furthest stage it reached."""
    if page in row.seen:
        return MISS_EXCLUDED_BY_SEEN
    if page in merged:
        return MISS_CUT_BY_CAP if merged.index(page) >= PAGE_CAP else MISS_CUT_BY_BUDGET
    if page in in_window:
        return MISS_BELOW_FLOOR
    if page in deep:
        return MISS_OUTSIDE_WINDOW
    if page not in indexed:
        return MISS_ABSENT_FROM_INDEX
    return MISS_NOT_MATCHED


def summarise(
    rows: Sequence[Row],
    results: Sequence[Mapping[str, Any]],
    *,
    floors: Mapping[str, float | None] | None,
    vector_index_present: bool,
    diagnose: bool = False,
    parent_names: bool = False,
) -> dict[str, Any]:
    n = len(results)

    def mean(arm: str, key: str) -> float | None:
        if not n:
            return None
        total = sum((len(r[arm]["pages"]) if key == "pages" else r[arm]["tokens"]) for r in results)
        return round(total / n, 3)

    delivered_total = sum(len(r.delivered) for r in rows if r.delivered is not None)
    repushed = sum(
        len(r["delivered_repushed_by_baseline"])
        for r in results
        if "delivered_repushed_by_baseline" in r
    )
    legs: dict[str, Counter[str]] = {arm: Counter() for arm in ARMS}
    for r in results:
        for arm in ARMS:
            legs[arm][r[arm]["vector_leg"]] += 1
    delivered_summary: dict[str, Any] = {
        "rows_with_delivered": sum(1 for r in rows if r.delivered is not None),
        "pages": delivered_total,
        "pushed_again_by_baseline": repushed,
        "share_pushed_again_by_baseline": (
            round(repushed / delivered_total, 4) if delivered_total else None
        ),
    }
    if diagnose:
        reasons = Counter(
            reason for r in results for reason in r.get("delivered_miss_reasons", {}).values()
        )
        delivered_summary["miss_reasons"] = {
            reason: reasons.get(reason, 0) for reason in MISS_REASONS
        }
    return {
        "rows": n,
        "mean_tokens_per_push": {arm: mean(arm, "tokens") for arm in ARMS},
        "mean_pages_per_push": {arm: mean(arm, "pages") for arm in ARMS},
        "pages_reached_by_one_arm_only": {
            "baseline": sum(len(r["baseline_only"]) for r in results),
            "variant": sum(len(r["variant_only"]) for r in results),
        },
        "delivered": delivered_summary,
        "vector_index_present": vector_index_present,
        "vector_leg_rows": {arm: dict(legs[arm]) for arm in ARMS},
        "settings": {
            "page_cap": PAGE_CAP,
            "token_budget": TOKEN_BUDGET,
            "floors": dict(floors) if floors is not None else None,
            "fusion": dict(FUSION_SETTINGS),
            "parent_names": parent_names,
        },
    }


# ---------------------------------------------------------------------------
# Row builder: push-ledger rows -> harness input rows
# ---------------------------------------------------------------------------

#: How a ledger id resolved against the index (see "Building rows").
ID_STATUSES = ("filename", "uid", "unresolved", "ambiguous")

#: ``--seen-sources`` name for the ledger rows an explicit ``recall`` call writes
#: (they carry no ``source`` key).
SOURCE_RECALL = "recall"


def _uid_token(filename: str) -> str:
    """The text before the first ``-`` of a filename's basename (``.md`` dropped)."""
    base = filename.rsplit("/", 1)[-1]
    if base.endswith(".md"):
        base = base[:-3]
    return base.split("-", 1)[0]


class IdResolver:
    """Resolve push-ledger ids to index filenames."""

    def __init__(self, filenames: Iterable[str]) -> None:
        self.filenames = set(filenames)
        self._by_token: dict[str, list[str]] = {}
        for fn in sorted(self.filenames):
            self._by_token.setdefault(_uid_token(fn), []).append(fn)

    def resolve(self, ident: str) -> tuple[str, str]:
        """Return ``(value, status)``; an unresolved or ambiguous id is returned as given."""
        if ident in self.filenames:
            return ident, "filename"
        if "/" not in ident:
            matches = self._by_token.get(ident, [])
            if len(matches) == 1:
                return matches[0], "uid"
            if len(matches) > 1:
                return ident, "ambiguous"
        return ident, "unresolved"


def read_index_filenames(index_dir: Path) -> list[str]:
    """Every value in the ``filename`` column of the index (read-only)."""
    conn = ctx._open_ro(index_dir)
    try:
        return [r[0] for r in conn.execute("SELECT filename FROM wiki")]
    finally:
        conn.close()


def resolve_rows(
    rows: Sequence[Row], resolver: IdResolver
) -> tuple[list[Row], list[list[str]], dict[str, dict[str, int]]]:
    """Each row's ``seen`` and ``delivered`` as index filenames.

    Returns the rows, each row's ``delivered`` ids that name no single page, and
    how every id resolved. Such an id stays in the row, so it is still counted.
    """
    counts: dict[str, Counter[str]] = {"delivered": Counter(), "seen": Counter()}
    out: list[Row] = []
    unresolved: list[list[str]] = []
    for row in rows:
        missing: list[str] = []
        seen = _resolve_ids(sorted(row.seen), resolver, counts["seen"], [])
        delivered = (
            tuple(_resolve_ids(row.delivered, resolver, counts["delivered"], missing))
            if row.delivered is not None
            else None
        )
        out.append(dataclasses.replace(row, seen=frozenset(seen), delivered=delivered))
        unresolved.append(missing)
    return out, unresolved, _id_counts(counts)


def _resolve_ids(
    ids: Iterable[str], resolver: IdResolver, counts: Counter[str], missing: list[str]
) -> list[str]:
    """*ids* resolved, without repeats; tallies each and collects the unmatched."""
    out: dict[str, None] = {}
    for ident in ids:
        value, status = resolver.resolve(ident)
        counts[status] += 1
        out[value] = None
        if status in ("unresolved", "ambiguous") and ident not in missing:
            missing.append(ident)
    return list(out)


def _id_counts(counts: Mapping[str, Counter[str]]) -> dict[str, dict[str, int]]:
    return {
        kind: {status: found.get(status, 0) for status in ID_STATUSES}
        for kind, found in counts.items()
    }


def read_ledger(path: Path) -> list[dict[str, Any]]:
    """The ledger's JSON objects in file order; a torn or non-object line is skipped."""
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _item_ids(rec: Mapping[str, Any]) -> list[str]:
    items = rec.get("items")
    if not isinstance(items, list):
        return []
    return [it["id"] for it in items if isinstance(it, dict) and isinstance(it.get("id"), str)]


def build_rows(
    ledger: Sequence[Mapping[str, Any]],
    resolver: IdResolver,
    *,
    limit: int | None = None,
    seen_sources: Collection[str] = ("sidecar",),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Turn push-ledger rows into harness input rows; return them with counts.

    See "Building rows" in the module docstring. The counts are only numbers:
    ledger rows read, rows built, rows left out by reason, and how each
    ``delivered`` and ``seen`` id resolved.
    """
    seen_by_session: dict[str, dict[str, None]] = {}
    kept: list[dict[str, Any]] = []
    left_out: Counter[str] = Counter()
    for rec in ledger:
        if rec.get("skip_reason"):
            left_out["skip_row"] += 1
            continue
        session = str(rec.get("session_id") or "")
        earlier = seen_by_session.setdefault(session, {})
        ids = _item_ids(rec)
        terms = rec.get("query_terms")
        if not ids:
            left_out["no_items"] += 1
        elif not isinstance(terms, list) or not terms:
            left_out["no_query_terms"] += 1
        else:
            kept.append({"terms": [str(t) for t in terms], "delivered": ids, "seen": list(earlier)})
        if str(rec.get("source") or SOURCE_RECALL) in seen_sources:
            earlier.update(dict.fromkeys(ids))
    if limit is not None:
        left_out["older_than_limit"] += max(0, len(kept) - limit)
        kept = kept[-limit:] if limit > 0 else []

    resolved: dict[str, Counter[str]] = {"delivered": Counter(), "seen": Counter()}
    rows = [
        {
            "id": f"row-{i:05d}",
            "prompt": "",
            "terms": k["terms"],
            "seen": _resolve_ids(k["seen"], resolver, resolved["seen"], []),
            "delivered": _resolve_ids(k["delivered"], resolver, resolved["delivered"], []),
        }
        for i, k in enumerate(kept, start=1)
    ]
    stats = {
        "ledger_rows": len(ledger),
        "rows_built": len(rows),
        "rows_left_out": dict(left_out),
        "id_resolution": _id_counts(resolved),
    }
    return rows, stats


def resolve_floors(
    fts5_floor: float | None, vector_floor: float | None
) -> dict[str, float | None] | None:
    """Explicit flags win; otherwise the live push's own resolver."""
    if fts5_floor is not None or vector_floor is not None:
        return {"fts5": fts5_floor, "vector": vector_floor}
    return ctx._resolve_push_relevance_floor(None)


def run(
    rows_path: Path,
    index_dir: Path,
    out_dir: Path,
    *,
    floors: Mapping[str, float | None] | None,
    allow_missing_vector: bool = False,
    wiki_root: Path | None = None,
    diagnose_misses: bool = False,
) -> dict[str, Any]:
    index_dir = index_dir.resolve()
    out_dir = out_dir.resolve()
    if out_dir == index_dir or index_dir in out_dir.parents:
        raise ValueError("--out must not be inside the search-index directory")
    rows = parse_rows(rows_path.read_text(encoding="utf-8").splitlines())
    vector_present = (index_dir / "wiki-vectors").is_dir()
    if not vector_present and not allow_missing_vector:
        raise ValueError(
            "no wiki-vectors/ under the index directory: both arms would be FTS5-only "
            "(pass --allow-missing-vector to run anyway)"
        )
    unresolved: list[list[str]] = [[] for _ in rows]
    id_resolution: dict[str, dict[str, int]] | None = None
    if any(r.seen or r.delivered for r in rows):
        resolver = IdResolver(read_index_filenames(index_dir))
        rows, unresolved, id_resolution = resolve_rows(rows, resolver)
    results = [
        replay_row(
            r, cache_dir=index_dir, floors=floors, wiki_root=wiki_root, diagnose=diagnose_misses
        )
        for r in rows
    ]
    for row, result, missing in zip(rows, results, unresolved):
        if row.delivered is not None:
            result["delivered_unresolved"] = missing
    summary = summarise(
        rows,
        results,
        floors=floors,
        vector_index_present=vector_present,
        diagnose=diagnose_misses,
        parent_names=wiki_root is not None,
    )
    if id_resolution is not None:
        summary["id_resolution"] = id_resolution
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "rows.jsonl").write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in results), encoding="utf-8"
    )
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return summary


def _main_build_rows(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(prog="replay_push_merge.py build-rows")
    ap.add_argument("--ledger", type=Path, required=True, help="push-records ledger JSONL")
    ap.add_argument("--index", type=Path, required=True, help="search-index directory")
    ap.add_argument("--out", type=Path, required=True, help="input rows file to write")
    ap.add_argument("--limit", type=int, default=None, help="keep the N most recent rows")
    ap.add_argument(
        "--seen-sources",
        default="sidecar",
        help="comma-separated ledger sources whose pages count as seen (default: sidecar; "
        f"add {SOURCE_RECALL} for explicit recall calls)",
    )
    args = ap.parse_args(argv)
    try:
        rows, stats = build_rows(
            read_ledger(args.ledger),
            IdResolver(read_index_filenames(args.index)),
            limit=args.limit,
            seen_sources={s.strip() for s in args.seen_sources.split(",") if s.strip()},
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8"
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"replay_push_merge: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(stats, indent=2, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args_in = list(sys.argv[1:] if argv is None else argv)
    if args_in[:1] == ["build-rows"]:
        return _main_build_rows(args_in[1:])
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    ap.add_argument(
        "--rows",
        type=Path,
        required=True,
        help="frozen input JSONL; its `delivered` and `seen` take page uids, index "
        "filenames, or filenames with a subdirectory",
    )
    ap.add_argument("--index", type=Path, required=True, help="search-index directory")
    ap.add_argument("--out", type=Path, required=True, help="output directory")
    ap.add_argument("--fts5-floor", type=float, default=None)
    ap.add_argument("--vector-floor", type=float, default=None)
    ap.add_argument("--allow-missing-vector", action="store_true")
    ap.add_argument("--wiki", type=Path, default=None, help="wiki directory, for parent names")
    ap.add_argument(
        "--diagnose-misses", action="store_true", help="explain baseline re-push misses"
    )
    args = ap.parse_args(args_in)
    try:
        summary = run(
            args.rows,
            args.index,
            args.out,
            floors=resolve_floors(args.fts5_floor, args.vector_floor),
            allow_missing_vector=args.allow_missing_vector,
            wiki_root=args.wiki,
            diagnose_misses=args.diagnose_misses,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"replay_push_merge: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
