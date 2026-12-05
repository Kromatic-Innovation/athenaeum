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


def test_iter_reversed_crosses_block_boundaries(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    rows = [_ref(f"s{i}", 3, 1) for i in range(200)]
    _write_refs(cache, rows)
    led = local.ledger("push_references", cache_dir=cache)
    got = [r["session_id"] for r in led.iter_reversed(block_size=64)]
    assert got == [f"s{i}" for i in reversed(range(200))]


def test_recent_read_is_tail_bounded(tmp_path: Path, monkeypatch) -> None:
    """The recent read touches only the end of a large ledger: bytes read are
    bounded by a couple of blocks, not by the file size (a counter, not a timer)."""
    cache = tmp_path / "cache"
    _write_refs(cache, [_ref(f"s{i}", 5, 2) for i in range(50_000)])
    size = (cache / push_metrics.REFERENCE_RECORDS_FILENAME).stat().st_size
    read_bytes = 0
    real_open = Path.open

    class _Counting:
        def __init__(self, fh):
            self._fh = fh

        def read(self, *a):
            nonlocal read_bytes
            data = self._fh.read(*a)
            read_bytes += len(data)
            return data

        def __getattr__(self, name):
            return getattr(self._fh, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._fh.__exit__(*exc)

    def _open(self, *a, **kw):
        fh = real_open(self, *a, **kw)
        if self.name == push_metrics.REFERENCE_RECORDS_FILENAME:
            return _Counting(fh)
        return fh

    monkeypatch.setattr(Path, "open", _open)
    recs = push_metrics.read_recent_reference_records(20, cache)
    assert [r["session_id"] for r in recs][-1] == "s49999"
    assert len(recs) == 20
    assert 0 < read_bytes <= 2 * 65536 < size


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
