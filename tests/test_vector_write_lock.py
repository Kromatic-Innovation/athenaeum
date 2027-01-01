"""Vector index write exclusion, swap and runaway guard (issue athenaeum#3425)."""

from __future__ import annotations

import logging
import multiprocessing
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum import search as search_module
from athenaeum.search import (
    _VECTOR_DIR,
    _VECTOR_GENERATION,
    VectorBackend,
    _load_manifest,
    _read_generation,
    _vector_write_lock,
)
from athenaeum.storage import local

_OPENER = None


@pytest.fixture(autouse=True)
def _real_store_opener(open_test_store):
    """Expose the ``open_test_store`` opener to the module-level helper below."""
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


def _real_store(root):
    """A real store over *root* (athenaeum#4121); closed at teardown by the opener."""
    return _OPENER(root)

pytest.importorskip("chromadb")


def _record_swaps(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Record each full rebuild's swap of the vector directory (``Handoff.rebuild``)."""
    swaps: list[Path] = []
    real_rebuild = local.Handoff.rebuild

    def rebuild(self: Any) -> Any:
        swaps.append(Path(self._path))
        return real_rebuild(self)

    monkeypatch.setattr(local.Handoff, "rebuild", rebuild)
    return swaps


def _hold_lock(cache_dir: str, log_path: str, tag: str) -> None:
    with _vector_write_lock(Path(cache_dir)):
        with open(log_path, "a") as fh:
            fh.write(f"start {tag}\n")
            fh.flush()
        time.sleep(0.4)
        with open(log_path, "a") as fh:
            fh.write(f"end {tag}\n")
            fh.flush()


def test_write_lock_serializes_processes(tmp_path: Path) -> None:
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    log = tmp_path / "log.txt"
    ctx = multiprocessing.get_context("spawn")
    procs = [
        ctx.Process(target=_hold_lock, args=(str(cache), str(log), str(i)))
        for i in range(3)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    lines = log.read_text().split()
    # start/end pairs never interleave: start X, end X, start Y, end Y, ...
    events = [lines[i : i + 2] for i in range(0, len(lines), 2)]
    assert len(events) == 6
    for i in range(0, 6, 2):
        assert events[i][0] == "start"
        assert events[i + 1] == ["end", events[i][1]]


@pytest.fixture
def wiki(tmp_path: Path) -> Path:
    w = tmp_path / "wiki"
    w.mkdir()
    for name in ("alpha", "beta", "gamma"):
        (w / f"{name}.md").write_text(
            f"---\nname: {name.title()}\ndescription: page {name}\n---\n\nBody of {name}.\n"
        )
    return w


def test_concurrent_build_index_write_sections_never_overlap(
    wiki: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    state = {"active": 0, "max": 0}
    guard = threading.Lock()
    real = VectorBackend._add_records

    def spy(self: Any, collection: Any, records: Any, *args: Any) -> None:
        with guard:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.2)
        try:
            real(self, collection, records, *args)
        finally:
            with guard:
                state["active"] -= 1

    monkeypatch.setattr(VectorBackend, "_add_records", spy)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            VectorBackend().build_index(_real_store(wiki.parent), cache, incremental=False)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors
    assert state["max"] == 1


def test_full_rebuild_swaps_atomically(
    wiki: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    vector_dir = cache / _VECTOR_DIR
    backend = VectorBackend()
    backend.build_index(_real_store(wiki.parent), cache)
    first_gen = _read_generation(vector_dir)
    assert first_gen

    seen: dict[str, Any] = {}
    real = VectorBackend._add_records

    def spy(self: Any, collection: Any, records: Any, *args: Any) -> None:
        # Mid-rebuild: readers still see the OLD, complete index, and the new
        # one is being built in a sibling dir.
        seen["gen"] = _read_generation(vector_dir)
        seen["has_store"] = (vector_dir / "chroma.sqlite3").is_file()
        seen["siblings"] = sorted(
            p.name for p in cache.iterdir() if p.name.startswith(f"{_VECTOR_DIR}.tmp-")
        )
        real(self, collection, records, *args)

    monkeypatch.setattr(VectorBackend, "_add_records", spy)
    backend.build_index(_real_store(wiki.parent), cache, incremental=False)

    assert seen["gen"] == first_gen
    assert seen["has_store"] is True
    assert len(seen["siblings"]) == 1
    # After the swap: new generation, no temp/aside leftovers, index queryable.
    assert _read_generation(vector_dir) not in (None, first_gen)
    assert not [p for p in cache.iterdir() if ".tmp-" in p.name or ".old-" in p.name]
    assert backend.query("alpha", cache)


def test_stale_temp_dirs_are_swept(wiki: Path, tmp_path: Path) -> None:
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    stale = cache / f"{_VECTOR_DIR}.tmp-deadbeef"
    stale.mkdir(parents=True)
    (stale / "junk").write_text("x")
    VectorBackend().build_index(_real_store(wiki.parent), cache, incremental=False)
    assert not stale.exists()


def test_manifest_without_index_forces_full_rebuild(
    wiki: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    backend = VectorBackend()
    backend.build_index(_real_store(wiki.parent), cache)
    manifest = cache / "vector-manifest.json"
    assert manifest.is_file()

    swaps = _record_swaps(monkeypatch)
    # Missing dir, then an empty dir: both must rebuild, never go incremental.
    for wreck in (lambda d: shutil.rmtree(d), lambda d: (shutil.rmtree(d), d.mkdir())):
        wreck(cache / _VECTOR_DIR)
        assert manifest.is_file()
        stored = _load_manifest(manifest)
        assert backend.incremental_reuse_blocker(cache, stored) is not None
        count = backend.build_index(_real_store(wiki.parent), cache)
        assert count == 3
        assert backend.query("beta", cache)
    assert len(swaps) == 2


def _stub_sizes(monkeypatch: pytest.MonkeyPatch, links: int, level0: int) -> None:
    def fake(cache_dir: Path, segment: str) -> dict[str, int]:
        return {"link_lists.bin": links, "data_level0.bin": level0}

    monkeypatch.setattr(search_module, "_segment_allocated", fake)


def test_runaway_reason_thresholds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vector_dir = tmp_path / _VECTOR_DIR
    (vector_dir / "seg").mkdir(parents=True)
    gib = 1024**3
    _stub_sizes(monkeypatch, links=100 * gib, level0=1 * gib)
    assert "link_lists.bin" in (search_module._runaway_segment_reason(vector_dir) or "")
    _stub_sizes(monkeypatch, links=1 * gib, level0=1 * gib)  # healthy ratio
    assert search_module._runaway_segment_reason(vector_dir) is None
    _stub_sizes(monkeypatch, links=1024, level0=0)  # tiny: under the floor
    assert search_module._runaway_segment_reason(vector_dir) is None


def test_size_guard_forces_full_rebuild_with_warning(
    wiki: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    backend = VectorBackend()
    backend.build_index(_real_store(wiki.parent), cache)
    gen = _read_generation(cache / _VECTOR_DIR)

    swaps = _record_swaps(monkeypatch)
    # Healthy: an unchanged incremental build does not swap.
    backend.build_index(_real_store(wiki.parent), cache)
    assert swaps == []

    # The segment dir must exist for the guard to look at it.
    seg = next(p for p in (cache / _VECTOR_DIR).iterdir() if p.is_dir())
    (seg / "link_lists.bin").touch()
    _stub_sizes(monkeypatch, links=200 * 1024**3, level0=1024**3)
    with caplog.at_level(logging.WARNING, logger="athenaeum.search"):
        count = backend.build_index(_real_store(wiki.parent), cache)
    assert count == 3
    assert len(swaps) == 1
    assert any("runaway" in r.getMessage() for r in caplog.records)
    assert _read_generation(cache / _VECTOR_DIR) != gen
    assert (cache / _VECTOR_DIR / _VECTOR_GENERATION).is_file()


def test_read_paths_never_create_the_vector_directory(tmp_path: Path) -> None:
    """Handing the directory to chromadb creates it, so every reader asks first (athenaeum#3262)."""
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    cache.mkdir()
    backend = VectorBackend()
    assert backend.query("anything", cache) == []
    assert backend.list_surface(cache, "wiki") == []
    assert backend.incremental_reuse_blocker(cache, {"embedding_model": "x"}) is not None
    assert search_module.list_surface_derived_data(cache, "wiki")["vector"] == []
    assert search_module.remove_surface_derived_data(cache, "wiki")["vector"] == 0
    assert not (cache / _VECTOR_DIR).exists()
