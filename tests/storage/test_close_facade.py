# SPDX-License-Identifier: Apache-2.0
"""A store is closed explicitly, not left to a full garbage collection (athenaeum#4070).

``open_store_scope`` and the undo-copy step of the decay sweep used to end with
``gc.collect()`` so the store they had opened stopped gating repository operations.
Each collection cost seconds in a large process. They now call
:func:`athenaeum.storage.close_facade`, which removes the store from the set of open
stores at once. Every test here runs with the collector disabled, so a store that
only a collection could remove shows up as one that is still open.
"""

from __future__ import annotations

import contextlib
import gc
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import decay_sweep, librarian, storage, store_decisions
from athenaeum.storage import facade as facade_module
from tests.storage.test_git_backend import git
from tests.storage.test_repository_gate import GIT, _answers, _handle, _knowledge
from tests.test_batch_mode import (
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _store_over,
)
from tests.test_librarian_deadline import _seed_knowledge_root
from tests.test_librarian_stuck_files import _raising_process_one


@contextlib.contextmanager
def _collector_off() -> Iterator[None]:
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


def _open_for(root: Path) -> list[Any]:
    return [f for f in facade_module._OPEN_FACADES if facade_module._is_root_of(f, str(root))]


def test_close_facade_removes_the_store_without_a_collection(tmp_path: Path) -> None:
    with _collector_off():
        store = storage.open_facade(GIT, tmp_path / "kb", create=True)
        assert store in facade_module._OPEN_FACADES
        storage.close_facade(store)
        assert store not in facade_module._OPEN_FACADES
        storage.close_facade(store)  # closing twice does nothing
        assert store not in facade_module._OPEN_FACADES


def test_open_store_scope_closes_the_store_when_the_block_ends_or_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_a: Any, **_k: Any) -> int:
        raise AssertionError("open_store_scope called gc.collect()")

    monkeypatch.setattr(gc, "collect", refuse)
    root = tmp_path / "kb"
    with _collector_off():
        before = len(facade_module._OPEN_FACADES)
        with store_decisions.open_store_scope(root, GIT):
            assert len(facade_module._OPEN_FACADES) == before + 1
        assert len(facade_module._OPEN_FACADES) == before
        with pytest.raises(RuntimeError, match="boom"):
            with store_decisions.open_store_scope(root, GIT):
                assert len(facade_module._OPEN_FACADES) == before + 1
                raise RuntimeError("boom")
        assert len(facade_module._OPEN_FACADES) == before


def test_the_undo_copy_step_closes_its_store_without_a_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
) -> None:
    seen: list[int] = []
    outcome: list[Exception | None] = [None]

    def fake_put(opened: Any, path: str, **_kw: Any) -> None:
        seen.append(len(facade_module._OPEN_FACADES))
        if outcome[0] is not None:
            raise outcome[0]

    monkeypatch.setattr(decay_sweep, "put_undo_for_path", fake_put)
    root = tmp_path / "kb"
    root.mkdir()
    undo_store = open_test_store(root)  # the caller's store: open for the whole test
    with _collector_off():
        before = len(facade_module._OPEN_FACADES)
        error = decay_sweep._put_undo_copies(undo_store, ["wiki/a.md"], GIT, tmp_path / "cache")
        assert error is None
        assert seen == [before + 1]  # open while the copy is made
        assert len(facade_module._OPEN_FACADES) == before  # closed after

        outcome[0] = OSError("disk full")
        error = decay_sweep._put_undo_copies(undo_store, ["wiki/a.md"], GIT, tmp_path / "cache")
        assert error is not None and "nothing was removed" in error
        assert len(facade_module._OPEN_FACADES) == before  # closed on a failure too


def test_a_closed_store_is_gated_exactly_as_a_dropped_one_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repository gate answers the same for a store closed explicitly with the
    collector off as for one the collector took, including the reopening by ``_revive``."""
    root, excluded = _knowledge(tmp_path)
    repo = _handle(root)
    inner = next(p.split("/")[0] for p in git(root, "ls-files").split() if p.endswith("x.md"))
    with _collector_off():
        for live in _open_for(root):
            storage.close_facade(live)
        assert _open_for(root) == []
        revived: list[Any] = []
        real_revive = facade_module._revive

        def spy(description: Any) -> Any:
            opened = real_revive(description)
            revived.append(opened)
            return opened

        monkeypatch.setattr(facade_module, "_revive", spy)
        closed = _answers(repo, inner)
    refusal = ("refused", "history.read", excluded)
    assert closed == {
        "raw listing": ["raw/a.md"],
        "raw read": b"raw\n",
        "inner listing": refusal,
        "inner read": refusal,
        "whole listing": refusal,
        "head": refusal,
    }
    assert revived, "the closed store was reopened by _revive, as a dropped one is"


def test_a_store_scope_leaves_the_gate_as_a_dropped_store_would(tmp_path: Path) -> None:
    root, excluded = _knowledge(tmp_path)
    repo = _handle(root)
    inner = next(p.split("/")[0] for p in git(root, "ls-files").split() if p.endswith("x.md"))
    reference = _answers(repo, inner)
    with _collector_off():
        with store_decisions.open_store_scope(root, GIT):
            assert any(f._knowledge_root == root for f in facade_module._OPEN_FACADES)
        after = _answers(repo, inner)
    assert after == reference
    assert reference["head"] == ("refused", "history.read", excluded)


def test_librarian_runs_do_not_accumulate_open_stores_or_collect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _seed_knowledge_root(tmp_path, n_files=1)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_THRESHOLD", "50")
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    fake_process_one, _calls = _raising_process_one(action="update:BigPage")
    monkeypatch.setattr("athenaeum.librarian.process_one", fake_process_one)
    store = _store_over(root)

    collections: list[int] = []
    real_collect = gc.collect

    def recording_collect(*args: Any, **kwargs: Any) -> int:
        collections.append(1)
        return real_collect(*args, **kwargs)

    def one_run() -> int:
        librarian.run(
            raw_store=store, wiki_store=store, store=store, max_api_calls=100, max_runtime=0
        )
        return len(facade_module._OPEN_FACADES)

    with _collector_off():
        monkeypatch.setattr(gc, "collect", recording_collect)
        counts = [one_run() for _ in range(4)]
    assert len(set(counts)) == 1, f"open stores grew across runs: {counts}"
    assert collections == [], "a librarian run called gc.collect()"
