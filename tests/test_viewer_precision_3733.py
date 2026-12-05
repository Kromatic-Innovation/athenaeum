"""Session precision + recent-session trend in the viewer payload (athenaeum#3733)."""

from __future__ import annotations

import json
import time
from pathlib import Path

from athenaeum import _cmd_viewer, push_metrics
from athenaeum.storage import local


def _ref(sid: str, pushed: int, referenced: int, ts: str = "2026-01-01T00:00:05Z") -> dict:
    return {
        "v": 1,
        "session_id": sid,
        "ts": ts,
        "pushed_count": pushed,
        "referenced_count": referenced,
        "referenced_ids": [f"id{i}" for i in range(referenced)],
        "precision": (referenced / pushed) if pushed else None,
    }


def _write_refs(cache_dir: Path, rows: list[dict], *, raw_tail: str = "") -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r) + "\n" for r in rows) + raw_tail
    (cache_dir / push_metrics.REFERENCE_RECORDS_FILENAME).write_text(text, encoding="utf-8")


def _payload(tmp_path: Path, cache_dir: Path, session: str | None, **kw) -> dict:
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True, exist_ok=True)
    return _cmd_viewer.build_viewer_data(
        session_id=session, path=knowledge, cache_dir=cache_dir, **kw
    )


def test_session_with_determination(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _write_refs(cache, [_ref("a", 4, 1), _ref("b", 4, 3)])
    data = _payload(tmp_path, cache, "b")
    assert data["precision"] == {"pushed": 4, "referenced": 3, "value": 0.75}
    assert data["schema_version"] == 1


def test_session_without_determination_is_null(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _write_refs(cache, [_ref("a", 4, 1)])
    assert _payload(tmp_path, cache, "nope")["precision"] is None
    assert _payload(tmp_path, cache, None)["precision"] is None


def test_zero_pushed_value_is_null(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _write_refs(cache, [_ref("z", 0, 0)])
    assert _payload(tmp_path, cache, "z")["precision"] == {
        "pushed": 0,
        "referenced": 0,
        "value": None,
    }


def test_latest_record_wins_for_duplicates(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _write_refs(cache, [_ref("a", 4, 1), _ref("b", 2, 2), _ref("a", 4, 4)])
    data = _payload(tmp_path, cache, "a")
    assert data["precision"]["referenced"] == 4
    recent = data["recent_precision"]
    assert [r["session_id"] for r in recent] == ["b", "a"]  # oldest -> newest
    assert recent[-1]["referenced"] == 4


def test_recent_list_order_limit_and_shape(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _write_refs(cache, [_ref(f"s{i}", 10, i) for i in range(30)])
    data = _payload(tmp_path, cache, None)
    recent = data["recent_precision"]
    assert [r["session_id"] for r in recent] == [f"s{i}" for i in range(10, 30)]
    assert set(recent[0]) == {"session_id", "ts", "pushed", "referenced", "value"}
    assert recent[-1]["value"] == 29 / 10
    assert [r["session_id"] for r in _payload(tmp_path, cache, None, recent_sessions=3)[
        "recent_precision"
    ]] == ["s27", "s28", "s29"]
    assert _payload(tmp_path, cache, None, recent_sessions=0)["recent_precision"] == []


def test_no_ledger_gives_empty(tmp_path: Path) -> None:
    data = _payload(tmp_path, tmp_path / "cache", "x")
    assert data["precision"] is None
    assert data["recent_precision"] == []


def test_torn_and_malformed_lines_tolerated(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    torn = 'not json\n{"session_id": "c", "pushed'
    _write_refs(cache, [_ref("a", 2, 1), _ref("b", 2, 2)], raw_tail=torn)
    recent = _payload(tmp_path, cache, None)["recent_precision"]
    assert [r["session_id"] for r in recent] == ["a", "b"]


def test_cli_flag_parses_and_defaults() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    _cmd_viewer.add_viewer_subparser(parser.add_subparsers())
    assert parser.parse_args(["viewer"]).recent_sessions == 20
    assert parser.parse_args(["viewer", "--recent-sessions", "0"]).recent_sessions == 0


def test_tail_last_requires_reference_only(tmp_path: Path, capsys) -> None:
    from athenaeum.cli import main

    rc = main(["push-metrics", "tail", "--json", "--last", "3", "--cache-dir", str(tmp_path)])
    assert rc == 2


def test_iter_reversed_crosses_block_boundaries(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    rows = [_ref(f"s{i}", 3, 1) for i in range(200)]
    _write_refs(cache, rows)
    led = local.ledger("push_references", cache_dir=cache)
    got = [r["session_id"] for r in led.iter_reversed(block_size=64)]
    assert got == [f"s{i}" for i in reversed(range(200))]


def test_recent_read_is_tail_bounded(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _write_refs(cache, [_ref(f"s{i}", 5, 2) for i in range(50_000)])
    start = time.perf_counter()
    recs = push_metrics.read_recent_reference_records(20, cache)
    elapsed = time.perf_counter() - start
    assert [r["session_id"] for r in recs][-1] == "s49999"
    assert len(recs) == 20
    assert elapsed < 0.5
