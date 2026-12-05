"""Session precision + recent-session trend in the viewer payload (athenaeum#3733)."""

from __future__ import annotations

import json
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


def test_reference_only_without_last_filters_the_drain(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """--reference-only on its own still emits only reference records."""
    from athenaeum.cli import main

    monkeypatch.delenv("ATHENAEUM_PUSH_METRICS_ENABLED", raising=False)
    cache = tmp_path / "cache"
    _write_refs(cache, [_ref("s1", 3, 1)])
    push = push_metrics.PushRecord(
        session_id="s1",
        ts="2026-01-01T00:00:01Z",
        query_hash="q",
        backend="fts5",
        items=[
            push_metrics.PushedItem(id="abcd1234", tier="internal", scope="owner", token_cost=5)
        ],
        source="sidecar",
    )
    assert push_metrics.record_push(push, cache_dir=cache)
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    base = ["push-metrics", "tail", "--json", "--cache-dir", str(cache), "--path", str(knowledge)]
    assert main(base) == 0
    every = [json.loads(x)["record_type"] for x in capsys.readouterr().out.splitlines()]
    assert sorted(every) == ["push", "reference"]
    assert main([*base, "--reference-only"]) == 0
    only = [json.loads(x)["record_type"] for x in capsys.readouterr().out.splitlines()]
    assert only == ["reference"]


def test_iter_reversed_crosses_block_boundaries(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    rows = [_ref(f"s{i}", 3, 1) for i in range(200)]
    _write_refs(cache, rows)
    led = local.ledger("push_references", cache_dir=cache)
    got = [r["session_id"] for r in led.iter_reversed(block_size=64)]
    assert got == [f"s{i}" for i in reversed(range(200))]


def test_recent_read_is_tail_bounded(tmp_path: Path, monkeypatch) -> None:
    """The recent read parses only the end of a large ledger: rows parsed are
    bounded by a couple of read blocks, not by the ledger's length (a counter,
    not a timer -- a whole-file read of 50k small rows is fast too)."""
    cache = tmp_path / "cache"
    rows = 50_000
    _write_refs(cache, [_ref(f"s{i}", 5, 2) for i in range(rows)])
    parsed = 0
    real_row = local._tolerant_row

    def _counting_row(line: bytes):
        nonlocal parsed
        parsed += 1
        return real_row(line)

    monkeypatch.setattr(local, "_tolerant_row", _counting_row)
    recs = push_metrics.read_recent_reference_records(20, cache)
    assert [r["session_id"] for r in recs][-1] == f"s{rows - 1}"
    assert len(recs) == 20
    # One 64 KiB block holds a few hundred of these rows; the whole file holds 50k.
    assert 20 <= parsed <= 2000


def _write_raw(cache_dir: Path, data: bytes) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / push_metrics.REFERENCE_RECORDS_FILENAME).write_bytes(data)


def test_iter_reversed_multibyte_split_across_blocks(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    rows = [dict(_ref(f"s{i}", 3, 1), note="\u00e9\u6f22\U0001f600" * 5) for i in range(60)]
    _write_raw(cache, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode())
    led = local.ledger("push_references", cache_dir=cache)
    got = list(led.iter_reversed(block_size=7))
    assert [r["session_id"] for r in got] == [f"s{i}" for i in reversed(range(60))]
    assert got[0]["note"] == rows[-1]["note"]


def test_iter_reversed_crlf_no_trailing_newline_and_empty(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    rows = [_ref(f"s{i}", 3, 1) for i in range(5)]
    _write_raw(cache, "\r\n".join(json.dumps(r) for r in rows).encode())
    led = local.ledger("push_references", cache_dir=cache)
    assert [r["session_id"] for r in led.iter_reversed(block_size=16)] == [
        f"s{i}" for i in reversed(range(5))
    ]
    _write_raw(cache, b"")
    assert list(led.iter_reversed()) == []
