# SPDX-License-Identifier: Apache-2.0
"""``athenaeum storage migrate`` moves the raise ledgers into the store (athenaeum#3660).

Before athenaeum#3660 the raise ledger and the raise-acceptance ledger sat in the
machine cache dir. Each test builds a store and, for a legacy install, writes those
cache files, then drives the real command (``athenaeum storage migrate``) and the
real run check. Covered: a fresh store, a legacy store (dry run, apply, second
apply), a store that already holds some of the rows, and an apply interrupted
between the store commit and the removal of the cache file.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from athenaeum import cli, layout_migrate, storage
from athenaeum.init import init_knowledge_dir
from athenaeum.raise_acceptance_ledger import ACCEPTANCE_LEDGER_FILENAME, AcceptanceRow, iter_rows
from athenaeum.raise_ledger import RAISE_LEDGER_FILENAME, RaiseRow, iter_raise_rows
from athenaeum.raise_ledgers_migrate import STEP
from athenaeum.storage import local

ORIGIN = "st_f2n6rb5hjc3t"
TARGET = "st_q7m2xk4vwz5d"
HASH = "sha256:" + "ab" * 32
BLOB = "0123456789abcdef0123456789abcdef01234567"
RIDS = ("rs_k3v7t2hq4m4xw7pd5n6b", "rs_aaaaaaaaaaaaaaaaaaaa", "rs_bbbbbbbbbbbbbbbbbbbb")
MIDS = ("rm_7d2c5w4kq4t3h6vx5pnb", "rm_bbbbbbbbbbbbbbbbbbbb", "rm_cccccccccccccccccccc")


def _raise_line(i: int) -> str:
    row = RaiseRow(
        raise_id=RIDS[i], seq=1, origin=ORIGIN, source_uid="5e1d09c3a7b24f86", target=TARGET,
        route="proposer", content_hash=HASH, sent_at="2026-11-18T09:30:00Z", state="sent",
    )  # fmt: skip
    return json.dumps(row.to_dict(), sort_keys=True)


def _acceptance_line(i: int) -> str:
    row = AcceptanceRow(
        ts="2026-11-18T09:31:02Z", disposition="accepted", kind="raise", raise_id=RIDS[i],
        message_id=MIDS[i], seq=1, origin=ORIGIN, target=TARGET,
        proposer={"iss": "https://git.example.net", "sub": "1203"}, location="bench",
        payload_hash=HASH, blob_id=BLOB,
    )  # fmt: skip
    return json.dumps(row.to_dict(), sort_keys=True)


LEDGERS = (
    (RAISE_LEDGER_FILENAME, _raise_line),
    (ACCEPTANCE_LEDGER_FILENAME, _acceptance_line),
)


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(path))
    return path


@pytest.fixture
def knowledge(tmp_path: Path, cache: Path) -> Path:
    root = tmp_path / "knowledge"
    init_knowledge_dir(root)
    return root


@pytest.fixture
def legacy(knowledge: Path, cache: Path) -> Path:
    """An install from before athenaeum#3660: both ledgers in the cache dir, two rows each."""
    cache.mkdir(exist_ok=True)
    for name, line in LEDGERS:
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


def test_the_step_ships_as_layout_version_1() -> None:
    assert STEP in layout_migrate.production_steps()
    assert (STEP.name, STEP.version) == ("raise-ledgers", 1)


class TestFreshStore:
    def test_nothing_to_move_and_the_run_is_not_refused(
        self, knowledge: Path, cache: Path, run_calls: list, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before = _snapshot(knowledge, cache)
        assert _migrate(knowledge) == 0
        assert "nothing to do" in capsys.readouterr().out
        assert _snapshot(knowledge, cache) == before
        assert not cache.exists()  # the check creates no cache dir either
        assert _run(knowledge) == 0
        assert len(run_calls) == 1


class TestLegacyStore:
    def test_dry_run_lists_both_ledgers_and_writes_nothing(
        self, legacy: Path, cache: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before = _snapshot(legacy, cache)
        assert _migrate(legacy) == 0
        out = capsys.readouterr().out
        assert "raise-ledgers" in out
        assert "raise-ledger" in out and "raise-acceptance-ledger" in out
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
        for name, line in LEDGERS:
            assert _store_lines(legacy, name) == [line(0), line(1)]
            assert not (cache / name).exists()
        assert _stamp(legacy) == layout_migrate.current_layout_version()
        store = storage.facade_for(legacy)
        assert [r.raise_id for r in iter_raise_rows(store)] == list(RIDS[:2])
        assert [r.message_id for r in iter_rows(store)] == list(MIDS[:2])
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


class TestMerge:
    def test_rows_the_store_already_holds_are_not_duplicated(
        self, legacy: Path, cache: Path
    ) -> None:
        # The store already holds row 1 and a newer row 2 the cache never saw.
        for name, line in LEDGERS:
            (legacy / "wiki" / name).write_text(line(1) + "\n" + line(2) + "\n")
        assert _migrate(legacy, "--apply") == 0
        for name, line in LEDGERS:
            # The store's bytes stay first and unchanged; only row 0 was missing.
            assert _store_lines(legacy, name) == [line(1), line(2), line(0)]
            assert not (cache / name).exists()

    def test_a_line_the_cache_holds_twice_is_kept_twice(self, legacy: Path, cache: Path) -> None:
        name, line = LEDGERS[0]
        (cache / name).write_text(f"{line(0)}\n{line(0)}\n{{torn\n")
        assert _migrate(legacy, "--apply") == 0
        assert _store_lines(legacy, name) == [line(0), line(0), "{torn"]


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
        name, line = LEDGERS[0]
        assert _store_lines(legacy, name) == [line(0), line(1)]
        assert (cache / name).exists()
        assert _stamp(legacy) is None
        assert _run(legacy) == layout_migrate.EXIT_MIGRATION_PENDING

        monkeypatch.setattr(local.Text, "delete", real_delete)
        assert _migrate(legacy, "--apply") == 0
        for name, line in LEDGERS:
            assert _store_lines(legacy, name) == [line(0), line(1)]
            assert not (cache / name).exists()
        assert _stamp(legacy) == layout_migrate.current_layout_version()
        assert _run(legacy) == 0

    def test_finish_keeps_the_cache_file_when_the_store_lacks_a_row(
        self, legacy: Path, cache: Path, open_test_store
    ) -> None:
        ctx = layout_migrate.open_context(open_test_store(legacy))
        pending = layout_migrate.PendingMove(location="raise-ledger", summary="")
        assert STEP.finish is not None
        with pytest.raises(RuntimeError, match="cache file is kept"):
            STEP.finish(ctx, pending)
        assert (cache / RAISE_LEDGER_FILENAME).exists()

