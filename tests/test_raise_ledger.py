# SPDX-License-Identifier: Apache-2.0
"""Raise ledger (athenaeum#3001, raise S4): row shape, parser, readers, registry.

The ledger lives in the store's ``ledgers`` namespace (athenaeum#3660).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import raise_ledger as led
from athenaeum import storage
from athenaeum.init import init_knowledge_dir
from athenaeum.raise_ledger import (
    RAISE_LEDGER_FILENAME,
    RaiseRow,
    iter_raise_rows,
    latest_raise_row,
    latest_raise_rows,
    read_raise_ledger,
    record_raise,
)
from athenaeum.storage.filestore import ARTIFACT_REGISTRY

RID = "rs_k3v7t2hq4m4xw7pd5n6b"
RID2 = "rs_aaaaaaaaaaaaaaaaaaaa"
ORIGIN = "st_f2n6rb5hjc3t"
TARGET = "st_q7m2xk4vwz5d"
HASH = "sha256:" + "ab" * 32
NOW = datetime(2026, 11, 18, 9, 30, 0, tzinfo=timezone.utc)


def _row(**over: object) -> dict:
    d: dict = {
        "v": 1,
        "raise_id": RID,
        "seq": 1,
        "origin": ORIGIN,
        "source_uid": "5e1d09c3a7b24f86",
        "target": TARGET,
        "route": "proposer",
        "content_hash": HASH,
        "sent_at": "2026-11-18T09:30:00Z",
        "state": "sent",
    }
    d.update(over)
    return d


def _kw(**over: object) -> dict:
    d = _row(**over)
    d.pop("v")
    d.pop("sent_at")
    return d


def _write(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


@pytest.fixture
def kr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A knowledge root (its store holds the ledger); the cache dir is kept apart."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = tmp_path / "knowledge"
    init_knowledge_dir(root)
    return root


@pytest.fixture
def store(kr: Path) -> Any:
    return storage.facade_for(kr)


def _path(kr: Path) -> Path:
    """Where the store keeps the ledger: ``wiki/_raise_ledger.jsonl``."""
    return kr / "wiki" / RAISE_LEDGER_FILENAME


class TestRowFields:
    def test_row_has_the_fields_of_the_design(self) -> None:
        row = RaiseRow.from_dict(_row())
        assert row is not None
        assert set(row.to_dict()) == {
            "v", "raise_id", "seq", "origin", "source_uid", "target",
            "route", "content_hash", "sent_at", "state",
        }  # fmt: skip
        assert row.to_dict() == _row()

    def test_round_trip(self) -> None:
        row = RaiseRow.from_dict(_row())
        assert row is not None and RaiseRow.from_dict(row.to_dict()) == row

    @pytest.mark.parametrize("extra", ["body", "title", "path", "page", "uid"])
    def test_a_row_with_page_text_or_extra_key_is_malformed(self, extra: str) -> None:
        assert RaiseRow.from_dict(_row(**{extra: "page text"})) is None

    def test_a_missing_key_is_malformed(self) -> None:
        d = _row()
        del d["state"]
        assert RaiseRow.from_dict(d) is None


class TestParserValidatesEachField:
    @pytest.mark.parametrize(
        "field,bad",
        [
            ("v", 2),
            ("v", True),
            ("raise_id", "rs_short"),
            ("raise_id", "rm_aaaaaaaaaaaaaaaaaaaa"),
            ("raise_id", 5),
            ("seq", 0),
            ("seq", "1"),
            ("seq", True),
            ("origin", "rs_aaaaaaaaaaaaaaaaaaaa"),
            ("origin", "st_"),
            ("target", "not-a-store"),
            ("source_uid", "XYZ"),
            ("source_uid", "5e1d09c3a7b24f8"),
            ("source_uid", ["5e1d09c3"]),
            ("route", "bench"),
            ("content_hash", "md5:" + "a" * 32),
            ("content_hash", "sha256:" + "AB" * 32),
            ("content_hash", "sha256:abc"),
            ("sent_at", "2026-11-18"),
            ("sent_at", "2026-11-18T09:30:00+00:00"),
            ("state", "pending"),
            ("state", None),
        ],
    )
    def test_bad_field_is_malformed_not_raised(self, field: str, bad: object) -> None:
        assert RaiseRow.from_dict(_row(**{field: bad})) is None

    @pytest.mark.parametrize("uid", ["5e1d09c3a7b24f86", "5e1d09c3"])
    def test_both_uid_widths_are_accepted(self, uid: str) -> None:
        assert RaiseRow.from_dict(_row(source_uid=uid)) is not None

    @pytest.mark.parametrize("route", led.RAISE_ROUTES)
    def test_every_route_is_accepted(self, route: str) -> None:
        assert RaiseRow.from_dict(_row(route=route)) is not None

    @pytest.mark.parametrize("state", led.RAISE_STATES)
    def test_every_state_is_accepted(self, state: str) -> None:
        assert RaiseRow.from_dict(_row(state=state)) is not None

    @pytest.mark.parametrize("data", [None, [], "x", 3, {}])
    def test_non_row_input_is_none(self, data: object) -> None:
        assert RaiseRow.from_dict(data) is None

    def test_unhashable_field_value_does_not_raise(self) -> None:
        assert RaiseRow.from_dict(_row(route=["proposer"])) is None


class TestLedger:
    def test_append_then_read(self, store: Any) -> None:
        row = record_raise(store, now=NOW, **_kw())
        assert row.sent_at == "2026-11-18T09:30:00Z"
        assert iter_raise_rows(store) == [row]

    def test_append_only(self, kr: Path, store: Any) -> None:
        record_raise(store, now=NOW, **_kw())
        before = _path(kr).read_text()
        record_raise(store, now=NOW, **_kw(seq=2, state="superseded"))
        assert _path(kr).read_text().startswith(before)
        assert len(iter_raise_rows(store)) == 2

    def test_writer_refuses_a_bad_row_and_writes_nothing(self, kr: Path, store: Any) -> None:
        with pytest.raises(ValueError):
            record_raise(store, **_kw(route="bench"))
        assert not _path(kr).exists()

    def test_writer_has_no_text_parameter(self, store: Any) -> None:
        with pytest.raises(TypeError):
            record_raise(store, **_kw(body="page text"))  # type: ignore[arg-type]

    def test_missing_ledger_reads_empty(self, store: Any) -> None:
        assert read_raise_ledger(store) == ([], [])
        assert latest_raise_rows(store) == {}
        assert latest_raise_row(store, RID) is None

    def test_malformed_rows_are_reported_not_raised(self, kr: Path, store: Any) -> None:
        path = _path(kr)
        path.write_text(
            json.dumps(_row()) + "\n"
            + "{torn\n"
            + json.dumps(_row(state="bogus")) + "\n"
            + "\n"
            + "[1]\n"
        )  # fmt: skip
        rows, bad = read_raise_ledger(store)
        assert len(rows) == 1
        assert len(bad) == 3

    def test_non_utf8_and_deeply_nested_lines_are_reported_not_raised(
        self, kr: Path, store: Any
    ) -> None:
        path = _path(kr)
        path.write_bytes(
            json.dumps(_row()).encode()
            + b"\n\xff\xfe not utf8\n"
            + b"[" * 100000
            + b"\n"
            + json.dumps(_row(seq=2)).encode()
            + b"\n"
        )
        rows, bad = read_raise_ledger(store)
        assert [r.seq for r in rows] == [1, 2]
        assert len(bad) == 2

    def test_counter_example_reverse_order_resolves_to_seq_2(self, kr: Path, store: Any) -> None:
        _write(
            _path(kr),
            [_row(seq=2, state="retracted"), _row(seq=1)],
        )
        latest = latest_raise_row(store, RID)
        assert latest is not None
        assert latest.seq == 2 and latest.state == "retracted"

    def test_latest_per_raise_id(self, store: Any) -> None:
        record_raise(store, now=NOW, **_kw())
        record_raise(store, now=NOW, **_kw(seq=2, state="superseded"))
        record_raise(store, now=NOW, **_kw(raise_id=RID2))
        latest = latest_raise_rows(store)
        assert set(latest) == {RID, RID2}
        assert latest[RID].seq == 2 and latest[RID2].seq == 1

    def test_same_seq_later_row_wins(self, kr: Path, store: Any) -> None:
        _write(_path(kr), [_row(), _row(state="lapsed")])
        latest = latest_raise_row(store, RID)
        assert latest is not None and latest.state == "lapsed"

    def test_ledger_file_holds_only_ids_and_a_hash(self, kr: Path, store: Any) -> None:
        record_raise(store, now=NOW, **_kw())
        data = json.loads(_path(kr).read_text())
        assert set(data) == led._ROW_KEYS


class TestRegistryAndState:
    def test_registered_as_operational_store_durable_in_the_store(self) -> None:
        (entry,) = [e for e in ARTIFACT_REGISTRY if e.name == "raise-ledger"]
        assert entry.persistence_class == "operational"
        assert entry.operational_scope == "store-durable"
        assert (entry.face, entry.namespace) == ("store", "ledgers")
        assert entry.target == ("knowledge-root", f"wiki/{RAISE_LEDGER_FILENAME}")
        assert RAISE_LEDGER_FILENAME in entry.source_ref

    def test_a_write_lands_in_the_store_not_the_cache(self, kr: Path, store: Any) -> None:
        record_raise(store, now=NOW, **_kw())
        assert _path(kr).exists()
        assert not (kr.parent / "cache" / RAISE_LEDGER_FILENAME).exists()

    def test_never_added_to_the_recall_index(self, kr: Path, store: Any) -> None:
        from athenaeum.search import build_fts5_index, query_fts5_index

        wiki = kr / "wiki"
        cache = kr.parent / "cache"
        (wiki / "alpha.md").write_text(
            "---\nname: Alpha\ntype: principle\n---\nUnrelated page about gardening.\n"
        )
        record_raise(store, **_kw(source_uid="5e1d09c3a7b24f86"))
        build_fts5_index(store, cache, incremental=False)
        assert _path(kr).exists()
        for term in ("5e1d09c3a7b24f86", RID, "proposer"):
            assert query_fts5_index(term, cache) == []

    def test_no_production_module_writes_it_yet(self) -> None:
        src = Path(led.__file__).parent
        users = [
            p.name
            for p in src.glob("*.py")
            if p.name != "raise_ledger.py" and "record_raise" in p.read_text()
        ]
        assert users == []
