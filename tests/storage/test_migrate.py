# SPDX-License-Identifier: Apache-2.0
"""``athenaeum storage migrate``: the step framework, the layout stamp and the run refusal.

Issue athenaeum#3659 (first child of athenaeum#3227). The framework ships no step of
its own, so every test here registers a test step through the ``test_step`` fixture,
which always unregisters it again. The test step's legacy form is a ``state`` object
named ``_legacy_migrate_test_<x>.json``; its mover renames it to
``_migrated_test_<x>.json``. Each such object is one location, moved in one
transaction.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum import cli, layout_migrate, storage
from athenaeum.init import init_knowledge_dir
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import resolve as route

LEGACY_PREFIX = "_legacy_migrate_test_"
TARGET_PREFIX = "_migrated_test_"


def _detect(ctx: layout_migrate.MigrateContext) -> list[layout_migrate.PendingMove]:
    return [
        layout_migrate.PendingMove(
            location=listed.meta.key.name,
            summary=f"{listed.meta.key.name} -> "
            f"{listed.meta.key.name.replace(LEGACY_PREFIX, TARGET_PREFIX)}",
        )
        for listed in ctx.store.state.list(LEGACY_PREFIX)
    ]


class _Mover:
    """Renames one legacy object; ``fail_on`` makes the call for that location raise."""

    def __init__(self) -> None:
        self.fail_on: str | None = None
        self.calls: list[str] = []

    def __call__(
        self,
        ctx: layout_migrate.MigrateContext,
        txn: object,
        pending: layout_migrate.PendingMove,
    ) -> None:
        self.calls.append(pending.location)
        if pending.location == self.fail_on:
            raise RuntimeError("simulated interruption")
        (listed,) = ctx.store.state.list(pending.location)
        meta = ctx.store.state.stat(pending.location)
        txn.move(  # type: ignore[attr-defined]
            listed.location,
            storage.Key("state", pending.location),
            storage.Key("state", pending.location.replace(LEGACY_PREFIX, TARGET_PREFIX)),
            expect=meta.version,
        )


@pytest.fixture(autouse=True)
def _no_shipped_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide the steps the release ships, so these tests hold whatever ships later."""
    monkeypatch.setattr(layout_migrate, "production_steps", lambda: ())


@pytest.fixture
def mover() -> _Mover:
    return _Mover()


@pytest.fixture
def test_step(mover: _Mover) -> Iterator[layout_migrate.MigrateStep]:
    step = layout_migrate.MigrateStep(
        name="test-rename",
        version=1,
        description="rename the test's legacy state objects",
        detect=_detect,
        move=mover,
    )
    remove = layout_migrate.register_step(step)
    try:
        yield step
    finally:
        remove()


@pytest.fixture
def knowledge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "knowledge"
    init_knowledge_dir(root)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    return root


def _seed_legacy(root: Path, *names: str) -> None:
    with acting_as(RequestContext.system("cli")):
        store = storage.facade_for(root)
        for name in names:
            store.state.put(f"{LEGACY_PREFIX}{name}.json", b'{"n": 1}\n', expect=None)


def _snapshot(root: Path) -> dict[str, str]:
    """Every file under *root* (git internals included) and its content hash."""
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _wiki_names(root: Path) -> set[str]:
    return {p.name for p in (root / "wiki").iterdir()}


def _stamp(root: Path) -> dict[str, object] | None:
    path = root / "wiki" / layout_migrate.LAYOUT_STAMP_NAME
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _migrate(root: Path, *extra: str) -> int:
    return cli.main(["storage", "migrate", "--path", str(root), *extra])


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


def _run(root: Path, *extra: str) -> int:
    return cli.main(["run", "--knowledge-root", str(root), *extra])


class TestFreshStore:
    def test_nothing_to_do_and_dry_run_writes_nothing(
        self, knowledge: Path, test_step: object, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before = _snapshot(knowledge)
        assert _migrate(knowledge) == 0
        assert "nothing to do" in capsys.readouterr().out
        assert _snapshot(knowledge) == before

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_run_is_not_refused(
        self,
        knowledge: Path,
        test_step: object,
        run_calls: list[dict[str, object]],
        dry_run: bool,
    ) -> None:
        assert _run(knowledge, *(["--dry-run"] if dry_run else [])) == 0
        assert len(run_calls) == 1


class TestLegacyStore:
    def test_dry_run_lists_each_location_and_writes_nothing(
        self,
        knowledge: Path,
        test_step: object,
        mover: _Mover,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _seed_legacy(knowledge, "a", "b")
        before = _snapshot(knowledge)
        assert _migrate(knowledge) == 0
        out = capsys.readouterr().out
        assert "test-rename" in out
        assert f"{LEGACY_PREFIX}a.json -> {TARGET_PREFIX}a.json" in out
        assert f"{LEGACY_PREFIX}b.json -> {TARGET_PREFIX}b.json" in out
        assert "--apply" in out
        assert _snapshot(knowledge) == before
        assert mover.calls == []

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_run_is_refused_naming_the_command(
        self,
        knowledge: Path,
        test_step: object,
        run_calls: list[dict[str, object]],
        capsys: pytest.CaptureFixture[str],
        dry_run: bool,
    ) -> None:
        _seed_legacy(knowledge, "a")
        before = _snapshot(knowledge)
        rc = _run(knowledge, *(["--dry-run"] if dry_run else []))
        assert rc == layout_migrate.EXIT_MIGRATION_PENDING
        assert "athenaeum storage migrate" in capsys.readouterr().err
        assert run_calls == []
        assert _snapshot(knowledge) == before

    def test_apply_moves_and_stamps(self, knowledge: Path, test_step: object) -> None:
        _seed_legacy(knowledge, "a", "b")
        assert _migrate(knowledge, "--apply") == 0
        names = _wiki_names(knowledge)
        assert f"{TARGET_PREFIX}a.json" in names and f"{TARGET_PREFIX}b.json" in names
        assert not any(n.startswith(LEGACY_PREFIX) for n in names)
        assert _stamp(knowledge) == {"layout_version": 1}

    def test_older_stamp_is_refused_too(
        self,
        knowledge: Path,
        mover: _Mover,
        run_calls: list[dict[str, object]],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        step = layout_migrate.MigrateStep(
            name="test-rename-v2",
            version=2,
            description="rename the test's legacy state objects",
            detect=_detect,
            move=mover,
        )
        remove = layout_migrate.register_step(step)
        try:
            with acting_as(RequestContext.system("cli")):
                storage.facade_for(knowledge).state.put(
                    layout_migrate.LAYOUT_STAMP_NAME, b'{"layout_version": 1}\n'
                )
            _seed_legacy(knowledge, "a")
            assert _run(knowledge) == layout_migrate.EXIT_MIGRATION_PENDING
            assert run_calls == []
            assert _migrate(knowledge, "--apply") == 0
            assert _stamp(knowledge) == {"layout_version": 2}
            assert _run(knowledge) == 0
        finally:
            remove()


class TestMigratedStore:
    def test_second_run_reports_nothing_to_do(
        self,
        knowledge: Path,
        test_step: object,
        mover: _Mover,
        run_calls: list[dict[str, object]],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _seed_legacy(knowledge, "a")
        assert _migrate(knowledge, "--apply") == 0
        capsys.readouterr()
        mover.calls.clear()
        before = _snapshot(knowledge)
        assert _migrate(knowledge) == 0
        assert "nothing to do" in capsys.readouterr().out
        assert _migrate(knowledge, "--apply") == 0
        assert "nothing to do" in capsys.readouterr().out
        assert mover.calls == []
        assert _snapshot(knowledge) == before
        assert _run(knowledge) == 0
        assert len(run_calls) == 1


class TestInterruptedApply:
    def test_resumes_on_the_next_run(
        self,
        knowledge: Path,
        test_step: object,
        mover: _Mover,
        run_calls: list[dict[str, object]],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _seed_legacy(knowledge, "a", "b")
        mover.fail_on = f"{LEGACY_PREFIX}b.json"
        assert _migrate(knowledge, "--apply") != 0
        assert "athenaeum storage migrate --apply" in capsys.readouterr().err
        names = _wiki_names(knowledge)
        # The first location's transaction committed; the second staged nothing.
        assert f"{TARGET_PREFIX}a.json" in names
        assert f"{LEGACY_PREFIX}b.json" in names
        assert f"{TARGET_PREFIX}b.json" not in names
        assert _stamp(knowledge) is None
        assert _run(knowledge) == layout_migrate.EXIT_MIGRATION_PENDING

        mover.fail_on = None
        mover.calls.clear()
        assert _migrate(knowledge, "--apply") == 0
        # Only the location left over is moved again.
        assert mover.calls == [f"{LEGACY_PREFIX}b.json"]
        names = _wiki_names(knowledge)
        assert f"{TARGET_PREFIX}b.json" in names
        assert not any(n.startswith(LEGACY_PREFIX) for n in names)
        assert _stamp(knowledge) == {"layout_version": 1}
        assert _run(knowledge) == 0
        assert len(run_calls) == 1


class TestNoStepRegistered:
    """Production after athenaeum#3659 alone: no step, so ``run`` is exactly as before."""

    def test_no_step_means_layout_version_zero(self) -> None:
        assert layout_migrate.registered_steps() == ()
        assert layout_migrate.current_layout_version() == 0

    def test_the_run_check_neither_opens_nor_reads_a_store(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*args: object, **kwargs: object) -> None:
            raise AssertionError("the run check opened a store with no step registered")

        monkeypatch.setattr("athenaeum.storage.facade.facade_for", refuse)
        monkeypatch.setattr("athenaeum.storage.facade.open_store", refuse)
        store = MagicMock()
        assert layout_migrate.refuse_if_migration_pending(store) is None
        assert store.mock_calls == []

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_run_goes_on_with_a_legacy_form_and_no_step(
        self, knowledge: Path, run_calls: list[dict[str, object]], dry_run: bool
    ) -> None:
        _seed_legacy(knowledge, "a")
        assert _run(knowledge, *(["--dry-run"] if dry_run else [])) == 0
        assert len(run_calls) == 1

    def test_migrate_reports_nothing_to_do(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _seed_legacy(knowledge, "a")
        before = _snapshot(knowledge)
        assert _migrate(knowledge, "--apply") == 0
        assert "nothing to do" in capsys.readouterr().out
        assert _snapshot(knowledge) == before


class TestUnreadableStamp:
    def test_run_is_refused_with_the_reason(
        self,
        knowledge: Path,
        test_step: object,
        run_calls: list[dict[str, object]],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with acting_as(RequestContext.system("cli")):
            storage.facade_for(knowledge).state.put(layout_migrate.LAYOUT_STAMP_NAME, b"not json")
        assert _run(knowledge) == layout_migrate.EXIT_MIGRATION_PENDING
        assert layout_migrate.LAYOUT_STAMP_NAME in capsys.readouterr().err
        assert run_calls == []


class TestRegistration:
    def test_duplicate_name_or_version_is_refused(self, test_step: object, mover: _Mover) -> None:
        for name, version in (("test-rename", 7), ("other", 1)):
            with pytest.raises(ValueError):
                layout_migrate.register_step(
                    layout_migrate.MigrateStep(
                        name=name, version=version, description="x", detect=_detect, move=mover
                    )
                )

    def test_version_must_be_positive(self, mover: _Mover) -> None:
        with pytest.raises(ValueError):
            layout_migrate.MigrateStep(
                name="zero", version=0, description="x", detect=_detect, move=mover
            )

    def test_current_version_is_the_highest_registered(self, test_step: object) -> None:
        assert layout_migrate.current_layout_version() == 1


CACHE_LEGACY_PREFIX = "_cache_legacy_"


class TestTwoRootsShareOneCacheDir:
    """The cache dir is machine-global (athenaeum#3678): named first; the first root takes all."""

    @pytest.fixture
    def cache_step(self) -> Iterator[None]:
        def detect(ctx: layout_migrate.MigrateContext) -> list[layout_migrate.PendingMove]:
            if not ctx.cache_dir.is_dir():
                return []
            return [
                layout_migrate.PendingMove(location=p.name, summary=f"{p.name} -> state")
                for p in sorted(ctx.cache_dir.glob(f"{CACHE_LEGACY_PREFIX}*.json"))
            ]

        def move(
            ctx: layout_migrate.MigrateContext, txn: object, pending: layout_migrate.PendingMove
        ) -> None:
            src = ctx.cache_dir / pending.location
            ((location, key),) = route(ctx.store.state.ref(pending.location), config=ctx.config)
            txn.put(location, key, src.read_bytes(), expect=None)  # type: ignore[attr-defined]

        def finish(ctx: layout_migrate.MigrateContext, pending: layout_migrate.PendingMove) -> None:
            (ctx.cache_dir / pending.location).unlink()

        remove = layout_migrate.register_step(
            layout_migrate.MigrateStep(
                name="cache-ledgers",
                version=1,
                description="move cached ledgers into the store",
                detect=detect,
                move=move,
                finish=finish,
            )
        )
        try:
            yield
        finally:
            remove()

    def test_paths_printed_and_second_root_has_nothing_to_move(
        self,
        tmp_path: Path,
        knowledge: Path,
        cache_step: None,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        second = tmp_path / "second"
        init_knowledge_dir(second)
        cache = tmp_path / "cache"
        cache.mkdir(exist_ok=True)
        (cache / f"{CACHE_LEGACY_PREFIX}x.json").write_text('{"n": 1}\n', encoding="utf-8")

        def header(out: str) -> list[str]:
            return out.splitlines()[:2]

        assert _migrate(knowledge) == 0
        out = capsys.readouterr().out
        assert header(out) == [
            f"storage migrate: knowledge root: {knowledge.resolve()}",
            f"storage migrate: cache dir: {cache} (shared by every knowledge root)",
        ]
        assert "1 location(s) to move" in out

        assert _migrate(knowledge, "--apply") == 0
        out = capsys.readouterr().out
        assert header(out)[0].endswith(str(knowledge.resolve()))
        assert str(cache) in header(out)[1]
        assert out.index("cache dir:") < out.index("moved [cache-ledgers]")

        assert _migrate(second) == 0
        out = capsys.readouterr().out
        assert header(out)[0].endswith(str(second.resolve()))
        assert str(cache) in header(out)[1]
        assert "nothing to do" in out
        assert "location(s) to move" not in out
