# SPDX-License-Identifier: Apache-2.0
"""``athenaeum storage migrate`` moves three cache-dir ledgers into the store (athenaeum#3662).

Before athenaeum#3662 the decay-sweep records and the adapter provenance records sat
in the machine cache dir, and so did the redaction ledger under
``erasure.redaction_ledger: machine``. Each test builds a store and, for a legacy
install, writes those cache files, then drives the real command (``athenaeum storage
migrate``) and the real run check. Covered: a fresh store, a legacy store (dry run,
apply, second apply), a redaction ledger the store already holds rows of, an apply
interrupted between the store commit and the removal of the cache file, an erasure key
kept inside the store, and the writers themselves after the move.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from athenaeum import cli, erasure, layout_migrate, storage
from athenaeum.adapter_provenance import (
    PROVENANCE_LEDGER_FILENAME,
    AdapterProvenanceRecord,
    read_adapter_provenance,
    write_adapter_provenance,
)
from athenaeum.decay_sweep import (
    SWEEP_LEDGER_FILENAME,
    SweepLedgerRecord,
    read_sweep_ledger,
    write_sweep_ledger,
)
from athenaeum.erasure import REDACTION_LEDGER_FILENAME, build_redaction_record
from athenaeum.init import init_knowledge_dir
from athenaeum.layout_migrate_step import MigrateContext
from athenaeum.storage import local
from athenaeum.storage.screen import ScreeningError
from athenaeum.sweep_provenance_redaction_migrate import STEP
from tests.storage.facade_support import facade
from tests.storage.test_screening import PRIVATE, SentinelClassifier
from tests.storage.test_screening import config as screening_config

HMAC = "a1" * 32


def _sweep_line(i: int) -> str:
    rec = SweepLedgerRecord(
        page=f"wiki/status-{i}.md", bucket="daily", valid_until="2020-01-01",
        swept_at=f"2026-11-0{i + 1}T00:00:00Z", recovering_commit=f"{i:040x}",
    )  # fmt: skip
    return json.dumps(rec.to_dict(), separators=(",", ":"))


def _provenance_line(i: int) -> str:
    rec = AdapterProvenanceRecord(
        source="mural-board-summary", raw_ref=f"raw/mural-board-summary/board-{i}.md",
        page_uid=f"uid-{i}", source_object_id=f"board.{i}", fields={"template_only": False},
        recorded_at=f"2026-11-0{i + 1}T00:00:00Z",
    )  # fmt: skip
    return json.dumps(rec.to_dict(), separators=(",", ":"))


def _redaction_line(i: int, *, ts: str | None = None, content_hash: str = HMAC) -> str:
    rec = build_redaction_record(
        reason_code="erasure-demand", subject_ref=erasure.opaque_person_slug(f"{i:08x}"),
        data_class="pii", memory_class="entity", content_hash=content_hash,
        action_taken="store-off-corpus", ts=ts or f"2026-11-0{i + 1}T00:00:00Z",
    )  # fmt: skip
    return json.dumps(rec.to_dict(), separators=(",", ":"))


#: (location, ledger name, line builder) for each of the three.
LEDGERS = (
    ("decay-sweep-records-ledger", SWEEP_LEDGER_FILENAME, _sweep_line),
    ("adapter-provenance-records", PROVENANCE_LEDGER_FILENAME, _provenance_line),
    ("redaction-ledger", REDACTION_LEDGER_FILENAME, _redaction_line),
)


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cache"  # outside the knowledge root
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(path))
    monkeypatch.delenv("ATHENAEUM_REDACTION_LEDGER", raising=False)
    return path


@pytest.fixture
def knowledge(tmp_path: Path, cache: Path) -> Path:
    root = tmp_path / "knowledge"
    init_knowledge_dir(root)
    return root


@pytest.fixture
def legacy(knowledge: Path, cache: Path) -> Path:
    """An install from before athenaeum#3662: all three ledgers in the cache dir."""
    cache.mkdir(exist_ok=True)
    for _, name, line in LEDGERS:
        (cache / name).write_text(line(0) + "\n" + line(1) + "\n", encoding="utf-8")
    return knowledge


@pytest.fixture
def run_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Stand in for the librarian and the post-run index refresh; record each call."""
    calls: list[dict[str, object]] = []

    def fake_run(*args: object, **kwargs: object) -> int:
        calls.append(kwargs)
        return 0

    monkeypatch.setattr("athenaeum.librarian.run", fake_run)
    monkeypatch.setattr("athenaeum._cmd_run.refresh_index_after_run", lambda *a, **k: None)
    return calls


def _migrate(root: Path, *extra: str) -> int:
    return cli.main(["storage", "migrate", "--path", str(root), *extra])


def _run(root: Path) -> int:
    return cli.main(["run", "--knowledge-root", str(root)])


def _snapshot(*roots: Path) -> dict[str, str]:
    """Every file under *roots* (git internals included) and its content hash."""
    return {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for root in roots
        if root.exists()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _store_lines(root: Path, name: str) -> list[str]:
    path = root / "wiki" / name
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _stamp(root: Path) -> int | None:
    path = root / "wiki" / layout_migrate.LAYOUT_STAMP_NAME
    return json.loads(path.read_text())["layout_version"] if path.exists() else None


def test_the_step_ships_as_layout_version_3() -> None:
    assert STEP in layout_migrate.production_steps()
    assert (STEP.name, STEP.version) == ("sweep-provenance-redaction-ledgers", 3)


class TestFreshStore:
    def test_nothing_to_move_and_the_run_is_not_refused(
        self, knowledge: Path, cache: Path, run_calls: list, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before = _snapshot(knowledge, cache)
        assert _migrate(knowledge) == 0
        assert "nothing to do" in capsys.readouterr().out
        assert _snapshot(knowledge, cache) == before
        assert _run(knowledge) == 0
        assert len(run_calls) == 1


class TestLegacyStore:
    def test_dry_run_lists_all_three_and_writes_nothing(
        self, legacy: Path, cache: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before = _snapshot(legacy, cache)
        assert _migrate(legacy) == 0
        out = capsys.readouterr().out
        assert STEP.name in out
        for location, _, _ in LEDGERS:
            assert location in out
        assert _snapshot(legacy, cache) == before

    def test_the_run_is_refused_naming_the_command(
        self, legacy: Path, run_calls: list, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _run(legacy) == layout_migrate.EXIT_MIGRATION_PENDING
        assert "athenaeum storage migrate" in capsys.readouterr().err
        assert run_calls == []

    def test_apply_moves_every_row_in_order_and_removes_the_cache_files(
        self, legacy: Path, cache: Path, run_calls: list
    ) -> None:
        assert _migrate(legacy, "--apply") == 0
        for _, name, line in LEDGERS:
            assert _store_lines(legacy, name) == [line(0), line(1)]
            assert not (cache / name).exists()
        assert _stamp(legacy) == layout_migrate.current_layout_version()
        store = storage.facade_for(legacy)
        assert [r["page"] for r in read_sweep_ledger(store)] == [
            "wiki/status-0.md",
            "wiki/status-1.md",
        ]
        assert [r["page_uid"] for r in read_adapter_provenance(store)] == ["uid-0", "uid-1"]
        rows = erasure.read_redaction_ledger(store=store)
        assert [r["record_id"] for r in rows] == [
            json.loads(_redaction_line(i))["record_id"] for i in (0, 1)
        ]
        assert _run(legacy) == 0
        assert len(run_calls) == 1

    def test_a_second_apply_changes_nothing(
        self, legacy: Path, cache: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _migrate(legacy, "--apply") == 0
        before = _snapshot(legacy, cache)
        capsys.readouterr()
        assert _migrate(legacy, "--apply") == 0
        assert "nothing to do" in capsys.readouterr().out
        assert _snapshot(legacy, cache) == before


class TestRedactionMerge:
    def test_cache_rows_merge_into_the_store_ledger_without_duplicates(
        self, legacy: Path, cache: Path
    ) -> None:
        # The store already holds row 1 (the default location since athenaeum#3477) and a
        # newer row 2 the cache never saw.
        store_path = legacy / "wiki" / REDACTION_LEDGER_FILENAME
        store_path.write_text(_redaction_line(1) + "\n" + _redaction_line(2) + "\n")
        assert _migrate(legacy, "--apply") == 0
        # The store's bytes stay first and unchanged; only row 0 was missing.
        assert _store_lines(legacy, REDACTION_LEDGER_FILENAME) == [
            _redaction_line(1),
            _redaction_line(2),
            _redaction_line(0),
        ]
        assert not (cache / REDACTION_LEDGER_FILENAME).exists()

    def test_a_torn_tail_is_left_behind_and_a_malformed_whole_line_is_kept(
        self, legacy: Path, cache: Path
    ) -> None:
        (cache / REDACTION_LEDGER_FILENAME).write_text(
            _redaction_line(0) + "\n{bad}\n" + _redaction_line(1) + "\n" + '{"v":1,"record_i'
        )
        assert _migrate(legacy, "--apply") == 0
        assert _store_lines(legacy, REDACTION_LEDGER_FILENAME) == [
            _redaction_line(0),
            "{bad}",
            _redaction_line(1),
        ]
        assert not (cache / REDACTION_LEDGER_FILENAME).exists()

    def test_two_erasures_that_share_a_record_id_are_both_kept(
        self, legacy: Path, cache: Path
    ) -> None:
        """``record_id`` hashes the subject and the second only: the merge is by line."""
        ts = "2026-11-09T00:00:00Z"
        first = _redaction_line(5, ts=ts, content_hash="b2" * 32)
        second = _redaction_line(5, ts=ts, content_hash="c3" * 32)
        assert json.loads(first)["record_id"] == json.loads(second)["record_id"]
        (legacy / "wiki" / REDACTION_LEDGER_FILENAME).write_text(first + "\n")
        (cache / REDACTION_LEDGER_FILENAME).write_text(first + "\n" + second + "\n")
        assert _migrate(legacy, "--apply") == 0
        assert _store_lines(legacy, REDACTION_LEDGER_FILENAME) == [first, second]

    def test_a_key_inside_the_store_refuses_the_redaction_move(
        self, legacy: Path, cache: Path
    ) -> None:
        """The fingerprints never land beside the key that links them."""
        config = legacy / "athenaeum.yaml"
        key = legacy / "keys" / "erasure.key"
        prior = config.read_text() if config.exists() else ""
        config.write_text(prior + f"\nerasure:\n  key_source:\n    path: {key}\n")
        assert _migrate(legacy, "--apply") != 0
        assert _store_lines(legacy, REDACTION_LEDGER_FILENAME) == []
        assert (cache / REDACTION_LEDGER_FILENAME).exists()
        assert _stamp(legacy) is None


class TestInterruptedApply:
    def test_a_crash_before_the_cache_file_is_removed_resumes_without_duplicates(
        self, legacy: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, run_calls: list
    ) -> None:
        real_delete = local.Text.delete

        def crash(self: local.Text) -> bool:
            raise OSError("simulated crash after the store commit")

        monkeypatch.setattr(local.Text, "delete", crash)
        assert _migrate(legacy, "--apply") != 0  # the command reports the failure
        # The first ledger's rows are committed to the store, its cache file kept.
        _, name, line = LEDGERS[0]
        assert _store_lines(legacy, name) == [line(0), line(1)]
        assert (cache / name).exists()
        assert _stamp(legacy) is None
        assert _run(legacy) == layout_migrate.EXIT_MIGRATION_PENDING

        monkeypatch.setattr(local.Text, "delete", real_delete)
        assert _migrate(legacy, "--apply") == 0
        for _, name, line in LEDGERS:
            assert _store_lines(legacy, name) == [line(0), line(1)]
            assert not (cache / name).exists()
        assert _stamp(legacy) == layout_migrate.current_layout_version()
        assert _run(legacy) == 0

    def test_finish_keeps_the_cache_file_when_the_store_lacks_a_row(
        self, legacy: Path, cache: Path, open_test_store
    ) -> None:
        ctx = layout_migrate.open_context(open_test_store(legacy))
        assert STEP.finish is not None
        for location, name, _ in LEDGERS:
            pending = layout_migrate.PendingMove(location=location, summary="")
            with pytest.raises(RuntimeError, match="cache file is kept"):
                STEP.finish(ctx, pending)
            assert (cache / name).exists()


def test_the_writers_write_the_store_and_never_the_cache_dir(knowledge: Path, cache: Path) -> None:
    """After the move a sweep record, a provenance record and a redaction record written
    with the retired ``machine`` location all land in the store; the cache dir gets none."""
    store = storage.facade_for(knowledge)
    write_sweep_ledger([SweepLedgerRecord("wiki/x.md", "daily", None, "t", "ab" * 20)], store=store)
    write_adapter_provenance(
        [AdapterProvenanceRecord("mural-board-summary", "raw/x.md", "uid-x", "b.1", {}, "t")],
        store=store,
    )
    record = json.loads(_redaction_line(7))
    erasure.append_redaction_ledger(
        [
            build_redaction_record(
                **{
                    k: record[k]
                    for k in (
                        "reason_code",
                        "subject_ref",
                        "data_class",
                        "memory_class",
                        "content_hash",
                        "action_taken",
                        "ts",
                    )
                }
            )
        ],  # fmt: skip
        store=store,
        config={"erasure": {"redaction_ledger": "machine"}},
    )
    for _, name, _ in LEDGERS:
        assert len(_store_lines(knowledge, name)) == 1, name
        assert not (cache / name).exists(), name


class TestScreening:
    """The three store ledgers are ``verify``: a private value in any field is refused,
    never stored and never rewritten (athenaeum#3662)."""

    def test_a_private_value_in_a_cache_row_stops_the_move_loudly(
        self, tmp_path: Path, cache: Path
    ) -> None:
        store = facade(tmp_path, screening_config(), classifier=SentinelClassifier())
        root = tmp_path / "knowledge"
        cache.mkdir(exist_ok=True)
        (cache / SWEEP_LEDGER_FILENAME).write_text(
            json.dumps({"v": 1, "page": f"wiki/{PRIVATE}.md"}) + "\n", encoding="utf-8"
        )
        ctx = MigrateContext(store=store, knowledge_root=root, config=None, cache_dir=cache)
        with pytest.raises(ScreeningError, match="_decay_sweep_records") as refused:
            layout_migrate.apply(ctx)
        assert PRIVATE not in str(refused.value)
        assert (cache / SWEEP_LEDGER_FILENAME).exists()
        assert store.ledgers.meta(SWEEP_LEDGER_FILENAME) is None

    def test_a_private_provenance_value_is_refused_and_logged_not_raised(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = facade(tmp_path, screening_config(), classifier=SentinelClassifier())
        rec = AdapterProvenanceRecord(
            "mural-board-summary", "raw/x.md", "uid-x", "b.1", {"room": PRIVATE}, "t"
        )
        with caplog.at_level("WARNING", logger="athenaeum.adapter_provenance"):
            write_adapter_provenance([rec], store=store)
        assert "failed to append" in caplog.text
        assert PRIVATE not in caplog.text
        assert store.ledgers.meta(PROVENANCE_LEDGER_FILENAME) is None
