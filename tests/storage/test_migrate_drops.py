# SPDX-License-Identifier: Apache-2.0
"""``athenaeum storage migrate`` moves the drop ledger and quarantine (athenaeum#3661).

Before athenaeum#3661 the drop ledger (``_drops.jsonl``) and the
``librarian.drop_action: quarantine`` directory (``drop-quarantine/``) sat in the
machine cache dir. Each test builds a store and, for a legacy install, writes those
cache files, then drives the real command (``athenaeum storage migrate``) and the
real run check. Covered: a fresh store, a legacy store (dry run, apply, second
apply), rows the store already holds, an apply interrupted mid-quarantine, a store
that already holds a different file under a quarantined name, and a store whose
privacy screening rewrites what it is given.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import cli, layout_migrate, storage
from athenaeum.drops import DROP_LEDGER_FILENAME, iter_drops, quarantine_name
from athenaeum.drops_migrate import STEP
from athenaeum.init import init_knowledge_dir
from athenaeum.layout_migrate_step import MigrateContext
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import local
from tests.storage.facade_support import facade
from tests.storage.test_screening import NOTE, PRIVATE, ROUTED, SentinelClassifier, config

REFS = ("sessions/20260101T000000Z-aaaaaaaa.md", "sessions/20260102T000000Z-bbbbbbbb.md")
FILES = {REFS[0]: b"first dropped file\n", REFS[1]: b"second dropped file\n"}


def _row(i: int, *, excerpt: str = "an excerpt") -> str:
    return json.dumps(
        {
            "ts": f"2026-11-1{i}T09:30:00Z",
            "run_id": f"run-{i}",
            "raw_ref": f"sessions/{i}.md",
            "stage": "classify",
            "reason": None,
            "excerpt": excerpt,
        },
        sort_keys=True,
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


def _write_legacy(cache: Path, ledger: str) -> None:
    cache.mkdir(exist_ok=True)
    (cache / DROP_LEDGER_FILENAME).write_text(ledger, encoding="utf-8")
    for ref, data in FILES.items():
        path = cache / "drop-quarantine" / ref
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


@pytest.fixture
def legacy(knowledge: Path, cache: Path) -> Path:
    """An install from before athenaeum#3661: two ledger rows and two quarantined files."""
    _write_legacy(cache, _row(0) + "\n" + _row(1) + "\n")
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


def _store_lines(root: Path) -> list[str]:
    path = root / "wiki" / DROP_LEDGER_FILENAME
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _store_file(root: Path, ref: str) -> bytes | None:
    path = root / "wiki" / "_quarantine" / quarantine_name(ref)
    return path.read_bytes() if path.exists() else None


def _cache_files(cache: Path) -> list[str]:
    base = cache / "drop-quarantine"
    return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file())


def _stamp(root: Path) -> int | None:
    path = root / "wiki" / layout_migrate.LAYOUT_STAMP_NAME
    return json.loads(path.read_text())["layout_version"] if path.exists() else None


def test_the_step_ships_as_layout_version_2() -> None:
    assert STEP in layout_migrate.production_steps()
    assert (STEP.name, STEP.version) == ("drops", 2)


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
    def test_dry_run_lists_the_ledger_and_each_file_and_writes_nothing(
        self, legacy: Path, cache: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before = _snapshot(legacy, cache)
        assert _migrate(legacy) == 0
        out = capsys.readouterr().out
        assert "drops" in out and "drop-ledger" in out
        for ref in REFS:
            assert quarantine_name(ref) in out
        assert _snapshot(legacy, cache) == before

    def test_the_run_is_refused_naming_the_command(
        self, legacy: Path, run_calls: list, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _run(legacy) == layout_migrate.EXIT_MIGRATION_PENDING
        assert "athenaeum storage migrate" in capsys.readouterr().err
        assert run_calls == []

    def test_apply_moves_the_rows_and_the_files_and_removes_the_cache_copies(
        self, legacy: Path, cache: Path, run_calls: list
    ) -> None:
        assert _migrate(legacy, "--apply") == 0
        assert _store_lines(legacy) == [_row(0), _row(1)]
        assert not (cache / DROP_LEDGER_FILENAME).exists()
        for ref, data in FILES.items():
            assert _store_file(legacy, ref) == data
        assert _cache_files(cache) == []
        assert _stamp(legacy) == layout_migrate.current_layout_version()
        assert [r.run_id for r in iter_drops(storage.facade_for(legacy))] == ["run-0", "run-1"]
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
        (legacy / "wiki" / DROP_LEDGER_FILENAME).write_text(_row(1) + "\n" + _row(2) + "\n")
        assert _migrate(legacy, "--apply") == 0
        # The store's bytes stay first and unchanged; only row 0 was missing.
        assert _store_lines(legacy) == [_row(1), _row(2), _row(0)]
        assert not (cache / DROP_LEDGER_FILENAME).exists()

    def test_a_row_held_twice_is_kept_twice_and_an_unreadable_line_is_not_carried(
        self, legacy: Path, cache: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (cache / DROP_LEDGER_FILENAME).write_text(f"{_row(0)}\n{_row(0)}\n{{torn\n")
        assert _migrate(legacy) == 0
        assert "1 unreadable line(s)" in capsys.readouterr().out
        assert _migrate(legacy, "--apply") == 0
        assert _store_lines(legacy) == [_row(0), _row(0)]
        assert not (cache / DROP_LEDGER_FILENAME).exists()

    def test_a_different_file_under_the_same_name_is_never_replaced(
        self, legacy: Path, cache: Path
    ) -> None:
        other = legacy / "wiki" / "_quarantine" / quarantine_name(REFS[0])
        other.parent.mkdir(parents=True)
        other.write_bytes(b"a different file\n")
        assert _migrate(legacy, "--apply") != 0  # the command reports the refusal
        assert other.read_bytes() == b"a different file\n"
        assert REFS[0] in _cache_files(cache)  # kept for the operator to compare
        assert _stamp(legacy) is None


class TestInterruptedApply:
    def test_a_crash_mid_quarantine_resumes_with_no_loss_and_no_duplicate(
        self, legacy: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, run_calls: list
    ) -> None:
        real_delete = local.Area.delete
        deleted: list[str] = []

        def crash_on_second(self: local.Area, name: str) -> None:
            if deleted:
                raise OSError("simulated crash after the store commit")
            deleted.append(name)
            real_delete(self, name)

        monkeypatch.setattr(local.Area, "delete", crash_on_second)
        assert _migrate(legacy, "--apply") != 0  # the command reports the failure
        # The ledger and both files are committed; the second file's cache copy is kept.
        assert _store_lines(legacy) == [_row(0), _row(1)]
        assert [_store_file(legacy, ref) for ref in REFS] == list(FILES.values())
        assert _cache_files(cache) == [REFS[1]]
        assert _stamp(legacy) is None
        assert _run(legacy) == layout_migrate.EXIT_MIGRATION_PENDING

        monkeypatch.setattr(local.Area, "delete", real_delete)
        assert _migrate(legacy, "--apply") == 0
        assert _store_lines(legacy) == [_row(0), _row(1)]
        assert [_store_file(legacy, ref) for ref in REFS] == list(FILES.values())
        assert _cache_files(cache) == []
        assert _stamp(legacy) == layout_migrate.current_layout_version()
        assert _run(legacy) == 0

    def test_finish_keeps_the_cache_file_when_the_store_lacks_a_row(
        self, legacy: Path, cache: Path, open_test_store
    ) -> None:
        ctx = layout_migrate.open_context(open_test_store(legacy))
        pending = layout_migrate.PendingMove(location="drop-ledger", summary="")
        assert STEP.finish is not None
        with pytest.raises(RuntimeError, match="cache file is kept"):
            STEP.finish(ctx, pending)
        assert (cache / DROP_LEDGER_FILENAME).exists()


class TestScreeningStore:
    """A store that screens: the ledger's free text and a quarantined file are rewritten."""

    @pytest.fixture
    def screened(self, tmp_path: Path) -> Any:
        with acting_as(Caller.system("cli")):
            store = facade(tmp_path, config(), classifier=SentinelClassifier())
            cache = tmp_path / "cache"
            _write_legacy(cache, _row(0, excerpt=f"saw {PRIVATE} and {ROUTED}") + "\n")
            (cache / "drop-quarantine" / REFS[0]).write_bytes(NOTE.encode())
            yield MigrateContext(
                store=store, knowledge_root=tmp_path / "knowledge", config=config(), cache_dir=cache
            )

    def test_apply_terminates_and_a_re_detected_copy_is_not_copied_again(
        self, screened: Any
    ) -> None:
        ctx = screened
        layout_migrate.apply(ctx)
        text = ctx.store.ledgers.read(DROP_LEDGER_FILENAME).decode()
        assert PRIVATE not in text and ROUTED not in text
        assert [r.run_id for r in iter_drops(ctx.store)] == ["run-0"]
        held = ctx.store.quarantine.read(quarantine_name(REFS[0]))
        assert PRIVATE.encode() not in held and held != NOTE.encode()
        assert ctx.store.quarantine.read(quarantine_name(REFS[1])) == FILES[REFS[1]]
        assert not (ctx.cache_dir / DROP_LEDGER_FILENAME).exists()
        assert _cache_files(ctx.cache_dir) == []
        # A cache copy that reappears (an apply interrupted before its finish) is
        # recognized as already moved, not copied again.
        _write_legacy(ctx.cache_dir, _row(0, excerpt=f"saw {PRIVATE} and {ROUTED}") + "\n")
        (ctx.cache_dir / "drop-quarantine" / REFS[0]).write_bytes(NOTE.encode())
        for step in layout_migrate.registered_steps():
            if step is STEP:
                for pending in step.detect(ctx):
                    txn = ctx.store.transaction()
                    step.move(ctx, txn, pending)
                    txn.commit()
                    assert step.finish is not None
                    step.finish(ctx, pending)
        assert [r.run_id for r in iter_drops(ctx.store)] == ["run-0"]
        assert ctx.store.quarantine.read(quarantine_name(REFS[0])) == held
        assert _cache_files(ctx.cache_dir) == []

    def test_a_file_the_store_refuses_is_kept_and_named(self, screened: Any) -> None:
        ctx = screened
        bad = "sessions/20260103T000000Z-cccccccc.md"
        (ctx.cache_dir / "drop-quarantine" / bad).write_bytes(b"\xff\xfe not utf-8")
        with pytest.raises(RuntimeError, match=bad):
            layout_migrate.apply(ctx)
        assert bad in _cache_files(ctx.cache_dir)
        assert ctx.store.quarantine.meta(quarantine_name(bad)) is None
