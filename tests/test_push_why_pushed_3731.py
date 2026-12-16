# SPDX-License-Identifier: Apache-2.0
"""Tests for issue athenaeum#3731: push records say why a page was pushed
(score, rank, matched terms) and what was withheld, and the viewer exposes it."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from athenaeum import push_metrics
from athenaeum._cmd_viewer import enrich_payload, shape_viewer_payload
from athenaeum.context import build_context, record_context_push

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

PROMPT = "zebrafish migration"


@pytest.fixture()
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("ATHENAEUM_PUSH_RECORD_QUERY_TERMS", raising=False)
    monkeypatch.delenv("ATHENAEUM_PUSH_METRICS_ENABLED", raising=False)
    # Outside the store's root: a machine-local kind may not live inside a store location
    # (athenaeum#3486).
    cache_dir = tmp_path.with_name(tmp_path.name + "-cache")
    cache_dir.mkdir()
    conn = sqlite3.connect(cache_dir / "wiki-index.db")
    conn.execute(
        "CREATE VIRTUAL TABLE wiki USING fts5(filename, name, tags, aliases, "
        "description, audience UNINDEXED, type UNINDEXED, "
        'tokenize="porter unicode61")'
    )
    rows = [
        ("aaaa1111-zebrafish-migration.md", "Zebrafish Migration", "zebrafish migration notes"),
        ("bbbb2222-zebrafish.md", "Zebrafish", "zebrafish husbandry"),
        ("cccc3333-migration.md", "Migration", "migration plan"),
        ("dddd4444-other.md", "Other", "a zebrafish aside"),
    ]
    for fn, name, desc in rows:
        conn.execute(
            "INSERT INTO wiki VALUES (?, ?, 'zebrafish', '', ?, '|__access_open__|', 'reference')",
            (fn, name, desc),
        )
    conn.commit()
    conn.close()
    return cache_dir


def _push(cache: Path, **kw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    trace: dict[str, Any] = {}
    envelope = build_context(
        PROMPT, "sess-w", cache_dir=cache, search_backend="fts5", use_llm=False, trace=trace, **kw
    )
    assert record_context_push(envelope, cache_dir=cache, trace=trace)
    (row,) = push_metrics.read_push_records(cache)
    return envelope, row


def test_cap_withheld_candidates_are_recorded(cache: Path) -> None:
    envelope, row = _push(cache, n=2)
    pushed = [c["filename"] for c in envelope["candidates"]]
    assert len(pushed) == 2
    assert [it["rank"] for it in row["items"]] == [1, 2]
    assert all(isinstance(it["score"], float) for it in row["items"])
    assert row["withheld_total"] == 2
    assert {w["reason"] for w in row["withheld"]} == {"cap"}
    assert set(row["withheld"][0]) == {"id", "score", "reason"}
    ids = {it["id"] for it in row["items"]} | {w["id"] for w in row["withheld"]}
    assert ids == {"aaaa1111", "bbbb2222", "cccc3333", "dddd4444"}
    assert "zebrafish-migration" not in json.dumps(row)  # opaque ids only


def test_matched_terms_are_a_subset_of_query_terms(cache: Path) -> None:
    _, row = _push(cache, n=4)
    first = row["items"][0]
    assert set(first["matched_terms"]) <= set(row["query_terms"])
    assert "zebrafish" in first["matched_terms"]
    assert row["withheld"] == [] and row["withheld_total"] == 0


def test_matched_terms_respect_the_query_terms_opt_out(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`matched_terms` are prompt terms: the opt-out that drops `query_terms`
    drops them too, while score and rank (not prompt-derived) stay."""
    monkeypatch.setenv("ATHENAEUM_PUSH_RECORD_QUERY_TERMS", "0")
    _, row = _push(cache, n=4)
    assert "query_terms" not in row
    assert all("matched_terms" not in it for it in row["items"])
    assert all("rank" in it and "score" in it for it in row["items"])


def test_below_floor_and_budget_reasons(cache: Path) -> None:
    # A floor no BM25 rank can clear removes everything: nothing pushed.
    trace: dict[str, Any] = {}
    envelope = build_context(
        PROMPT, "s", cache_dir=cache, search_backend="fts5", use_llm=False,
        trace=trace, relevance_floor={"fts5": -1e9},
    )
    assert envelope["candidates"] == []
    assert {w["reason"] for w in trace["withheld"]} == {"below_floor"}
    assert len(trace["withheld"]) == 4
    # A tiny budget skips candidates that made the cap.
    trace = {}
    build_context(PROMPT, "s", cache_dir=cache, search_backend="fts5", use_llm=False,
                  trace=trace, n=4, budget=24)
    assert "budget" in {w["reason"] for w in trace["withheld"]}


def test_withheld_list_is_bounded_but_total_is_full(cache: Path) -> None:
    trace = {
        "withheld": [
            {"filename": f"{i:08x}-x.md", "score": -1.0, "reason": "cap"} for i in range(25)
        ]
    }
    env = {
        "session_id": "s", "query": "q", "backend": "fts5",
        "candidates": [{"filename": "aaaa1111-a.md", "audience": "", "token_cost": 5}],
    }
    assert record_context_push(env, cache_dir=cache, trace=trace)
    (row,) = push_metrics.read_push_records(cache)
    assert len(row["withheld"]) == 10 and row["withheld_total"] == 25


def test_legacy_row_parses_and_tails_without_new_keys(cache: Path) -> None:
    old = {
        "v": 1, "session_id": "s-old", "ts": "2026-01-01T00:00:00Z", "query_hash": "abc",
        "backend": "fts5",
        "items": [{"id": "x1", "tier": "internal", "scope": "open", "token_cost": 5}],
        "pushed_count": 1, "token_cost": 5, "token_cost_estimated": True, "source": "sidecar",
    }
    push_metrics.push_records_path(cache).write_text(json.dumps(old) + "\n", encoding="utf-8")
    (shaped,) = list(push_metrics.tail_records(cache_dir=cache))
    assert "withheld" not in shaped and "withheld_total" not in shaped
    assert set(shaped["items"][0]) == {"id", "tier", "scope", "token_cost"}


def test_tail_passes_new_keys_through(cache: Path) -> None:
    _, row = _push(cache, n=2)
    (shaped,) = list(push_metrics.tail_records(cache_dir=cache))
    assert shaped["withheld"] == row["withheld"]
    assert shaped["withheld_total"] == row["withheld_total"]
    assert shaped["items"][0]["rank"] == 1 and "score" in shaped["items"][0]


def test_viewer_exposes_last_turn_and_push_turns(cache: Path, store: StorageFacade) -> None:
    _push(cache, n=2)
    records = list(push_metrics.tail_records(cache_dir=cache))
    payload = shape_viewer_payload(session_id="sess-w", records=records)
    payload = enrich_payload(payload, store=store, cache_dir=cache)
    turn = payload["last_turn"]
    assert turn["withheld_total"] == 2 and len(turn["withheld"]) == 2
    assert [i["rank"] for i in turn["items"]] == [1, 2]
    by_id = {p["id"]: p for p in payload["pages"]}
    (pt,) = by_id["aaaa1111"]["push_turns"]
    assert set(pt) == {"ts", "score", "rank", "matched_terms"} and pt["rank"] == 1


def test_viewer_legacy_record_has_null_push_turn_fields(cache: Path, store: StorageFacade) -> None:
    old = {
        "record_type": "push", "ts": "2026-01-01T00:00:00Z", "source": "sidecar",
        "items": [{"id": "x1", "tier": "internal", "scope": "open", "token_cost": 5}],
    }
    payload = shape_viewer_payload(session_id="s", records=[old])
    payload = enrich_payload(payload, store=store, cache_dir=cache)
    assert "withheld" not in payload["last_turn"]
    (page,) = payload["pages"]
    assert page["push_turns"] == [
        {"ts": "2026-01-01T00:00:00Z", "score": None, "rank": None, "matched_terms": None}
    ]


def test_push_turns_ordered_oldest_first_and_per_record() -> None:
    def rec(ts: str, rank: int) -> dict[str, Any]:
        return {
            "record_type": "push", "ts": ts, "source": "sidecar",
            "items": [{"id": "p1", "tier": "internal", "scope": "open", "token_cost": 1,
                       "rank": rank, "score": -1.5}],
        }
    payload = shape_viewer_payload(session_id="s", records=[rec("2026-01-01T00:00:02Z", 2),
                                                            rec("2026-01-01T00:00:01Z", 1)])
    turns = payload["push_turns"]["p1"]
    assert [t["rank"] for t in turns] == [1, 2]


def test_ledger_bytes_delta_is_measured(capsys: pytest.CaptureFixture[str]) -> None:
    def rec(extra: bool) -> push_metrics.PushRecord:
        items = [
            push_metrics.PushedItem(
                id=f"{i:016x}", tier="internal", scope="open", token_cost=40,
                score=-3.1234567 if extra else None, rank=i + 1 if extra else None,
                matched_terms=["zebrafish", "migration"] if extra else None,
            )
            for i in range(7)
        ]
        r = push_metrics.PushRecord(
            session_id="s" * 36, ts="2026-01-01T00:00:00Z", query_hash="0" * 16,
            backend="fts5", items=items, source="sidecar",
            query_terms=["zebrafish", "migration", "notes"], extractor="model",
        )
        if extra:
            r.withheld = [
                push_metrics.WithheldItem(id=f"{i:016x}", score=-2.5, reason="cap")
                for i in range(10)
            ]
            r.withheld_total = 24
        return r

    before = len(json.dumps(rec(False).to_dict(), separators=(",", ":")))
    after = len(json.dumps(rec(True).to_dict(), separators=(",", ":")))
    with capsys.disabled():
        print(f"\n3731 ledger bytes: before={before} after={after} delta={after - before}")
    assert after > before


def test_tiny_scores_survive_rounding() -> None:
    """A weak BM25 match (about -1e-6) keeps its magnitude; distinct tiny scores stay distinct."""
    from athenaeum.push_metrics import _round_score

    assert _round_score(-2e-6) == -2e-6
    assert _round_score(-1.23456e-6) != _round_score(-1.3e-6)
    assert _round_score(-12.345678) == -12.35
