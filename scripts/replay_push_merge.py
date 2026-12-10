#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Offline replay of the per-turn push merge: baseline arm vs fused arm (athenaeum#3791).

Runs two ways of merging the push's two search legs over the same frozen input
rows and reports which pages each arm would push. It calls no language model
(the query terms are recorded in the input, never extracted) and writes only
under ``--out``.

Usage::

    python scripts/replay_push_merge.py --rows rows.jsonl --index <cache-dir> --out <out-dir>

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
FTS5-only.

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
    Page filenames already pushed earlier in the session. Both arms exclude
    them from both legs.
``delivered`` (list of strings, optional)
    Page filenames the real push delivered for this turn. Used only for the
    summary's "baseline re-push" share.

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

Not replayed: parent-name resolution, the top-hit excerpt and the linked
neighbour block, none of which the merge decides. A push's token count is the
preamble plus the packed bullets, and 0 when no page is pushed.

Output
------

``rows.jsonl``: per input row, ``id``; per arm (``baseline``, ``variant``)
``pages`` (filenames, in push order) and ``tokens``; ``baseline_only`` and
``variant_only`` (pages only one arm pushed); ``vector_leg`` per arm
(``vector``, ``fts5-fallback`` when the vector query was answered from FTS5
because chromadb is missing, or ``no-hits``); and, when the row has
``delivered``, ``delivered_repushed_by_baseline``. Prompts and page text are
never written.

``summary.json``: row count, per-arm mean tokens and mean pages per push, the
total pages reached by only one arm, the delivered-page share the baseline
pushes again (pooled over rows with ``delivered``), the floors and the
fusion settings used, and how many rows each vector-leg status covers.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from athenaeum import context as ctx
from athenaeum.config import (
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
    candidates: list[ctx.Candidate],
) -> tuple[list[ctx.Candidate], int]:
    """Dedupe, cap and budget-pack one arm's merged order; return pages and tokens."""
    merged = ctx._dedupe(candidates)
    capped = ctx._apply_cap(merged, PAGE_CAP, {})
    packed = ctx._apply_budget(capped, TOKEN_BUDGET, ctx.PREAMBLE, {})
    tokens = ctx.estimate_tokens(ctx.PREAMBLE) + sum(c.token_cost for c in packed) if packed else 0
    return packed, tokens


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
) -> dict[str, Any]:
    """Run both arms on one row and return its result dict (no prompt text)."""
    window = max(ctx.CANDIDATE_WINDOW, PAGE_CAP)
    fts5: list[ctx.Candidate] = []
    vec_baseline: list[ctx.Candidate] = []
    vec_variant: list[ctx.Candidate] = []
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
        finally:
            conn.close()

    def floored(cands: list[ctx.Candidate]) -> list[ctx.Candidate]:
        if floors is None:
            return cands
        return ctx._apply_relevance_floor(cands, floors)

    fts5 = floored(fts5)
    vec_baseline = floored(vec_baseline)
    vec_variant = floored(vec_variant)

    base_packed, base_tokens = _pack(
        [dataclasses.replace(c) for c in fts5] + [dataclasses.replace(c) for c in vec_baseline]
    )
    var_packed, var_tokens = _pack(fuse_candidates(vec_variant, fts5, n=window))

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
    return result


def summarise(
    rows: Sequence[Row],
    results: Sequence[Mapping[str, Any]],
    *,
    floors: Mapping[str, float | None] | None,
    vector_index_present: bool,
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
    return {
        "rows": n,
        "mean_tokens_per_push": {arm: mean(arm, "tokens") for arm in ARMS},
        "mean_pages_per_push": {arm: mean(arm, "pages") for arm in ARMS},
        "pages_reached_by_one_arm_only": {
            "baseline": sum(len(r["baseline_only"]) for r in results),
            "variant": sum(len(r["variant_only"]) for r in results),
        },
        "delivered": {
            "rows_with_delivered": sum(1 for r in rows if r.delivered is not None),
            "pages": delivered_total,
            "pushed_again_by_baseline": repushed,
            "share_pushed_again_by_baseline": (
                round(repushed / delivered_total, 4) if delivered_total else None
            ),
        },
        "vector_index_present": vector_index_present,
        "vector_leg_rows": {arm: dict(legs[arm]) for arm in ARMS},
        "settings": {
            "page_cap": PAGE_CAP,
            "token_budget": TOKEN_BUDGET,
            "floors": dict(floors) if floors is not None else None,
            "fusion": dict(FUSION_SETTINGS),
        },
    }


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
    results = [replay_row(r, cache_dir=index_dir, floors=floors) for r in rows]
    summary = summarise(rows, results, floors=floors, vector_index_present=vector_present)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "rows.jsonl").write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in results), encoding="utf-8"
    )
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    ap.add_argument("--rows", type=Path, required=True, help="frozen input JSONL")
    ap.add_argument("--index", type=Path, required=True, help="search-index directory")
    ap.add_argument("--out", type=Path, required=True, help="output directory")
    ap.add_argument("--fts5-floor", type=float, default=None)
    ap.add_argument("--vector-floor", type=float, default=None)
    ap.add_argument("--allow-missing-vector", action="store_true")
    args = ap.parse_args(argv)
    try:
        summary = run(
            args.rows,
            args.index,
            args.out,
            floors=resolve_floors(args.fts5_floor, args.vector_floor),
            allow_missing_vector=args.allow_missing_vector,
        )
    except (ValueError, OSError) as exc:
        print(f"replay_push_merge: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
