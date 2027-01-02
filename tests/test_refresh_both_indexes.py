# SPDX-License-Identifier: Apache-2.0
"""Every refresh with the vector backend keeps the FTS5 index current (athenaeum#4418).

``recall`` finds exact names and aliases in the FTS5 index whatever the backend, so a
refresh that built only the vector index left a new alias unfound. The vector build is
a stub that records what the real one records (its manifest) and embeds nothing; every
person here is invented.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from athenaeum import doctor, index_rebuild_marker, search, storage
from athenaeum._cli_shared import rebuild_recall_index, refresh_index_after_run
from athenaeum.cli import main
from athenaeum.enumeration import enumerate_entities
from athenaeum.librarian import reindex, session_end
from athenaeum.mcp_server import _refresh_extra_root_index, recall_search
from athenaeum.models import audience_index_string, parse_frontmatter
from athenaeum.request_context import RequestContext
from athenaeum.storage import load_config, local
from tests.environ_support import child_environ

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

_SRC = Path(__file__).resolve().parents[1] / "src" / "athenaeum"


class Vectors:
    """Stands in for the vector build: same scan, same manifest, no embeddings."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.raises: BaseException | None = None

    def build(
        self, store: StorageFacade, cache_dir: Path, *, location: str | None = None, **kw: Any
    ) -> int:
        self.calls.append(kw)
        if self.raises is not None:
            raise self.raises
        started = time.time()
        wiki = search._wiki_at(store, location)
        rows = list(
            search._scan_indexed_records(
                wiki.store,
                kw["indexed_roots"],
                wiki_location=wiki.location,
                include_globs=kw["include_globs"],
                exclude_globs=kw["exclude_globs"],
                config=kw["config"],
            )
        )
        folder = Path(cache_dir) / "wiki-vectors"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "chroma.sqlite3").write_bytes(b"")
        backend = search.VectorBackend()
        search._write_manifest(
            Path(cache_dir) / search._VECTOR_MANIFEST,
            {row[0]: row[2] for row in rows},
            {
                "embedding_model": backend.embedding_model,
                "metadata_schema_version": backend._METADATA_SCHEMA_VERSION,
                "wiki_root": search._wiki_source(wiki),
                "built_at": started,
            },
            stats={row[0]: row[5] for row in rows},
            last_full_rehash_at=started,
        )
        return len(rows)


@pytest.fixture()
def vectors(monkeypatch: pytest.MonkeyPatch) -> Vectors:
    stub = Vectors()
    monkeypatch.setattr(search, "build_vector_index", stub.build)
    # The stub stands in for an installed chromadb.
    find = search.importlib.util.find_spec
    monkeypatch.setattr(
        search.importlib.util,
        "find_spec",
        lambda name, *a: object() if name == "chromadb" else find(name, *a),
    )

    def query(self: object, query: str, cache_dir: Path, **kwargs: object) -> list:
        return [("other.md", "Quentin Abara", 0.4)]

    monkeypatch.setattr(search.VectorBackend, "query", query)
    return stub


def _page(root: Path, filename: str, name: str, *aliases: str, extra: str = "") -> Path:
    listed = "".join(f"  - {alias}\n" for alias in aliases)
    text = f"---\nname: {name}\ntype: person\n{extra}"
    text += (f"aliases:\n{listed}" if aliases else "") + "---\n\nA short note.\n"
    path = root / "wiki" / filename
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture()
def root(tmp_path: Path, store: StorageFacade) -> Path:
    (tmp_path / "wiki").mkdir()
    (tmp_path / "athenaeum.yaml").write_text("search_backend: vector\n", encoding="utf-8")
    _page(tmp_path, "target.md", "Rosalind Ettinger")
    _page(tmp_path, "other.md", "Quentin Abara")
    return tmp_path


@pytest.fixture()
def cache(tmp_path: Path) -> Path:
    folder = tmp_path.with_name(tmp_path.name + "-cache")
    folder.mkdir()
    return folder


def _rows(cache: Path) -> dict[str, tuple[str, str]]:
    conn = sqlite3.connect(cache / "wiki-index.db")
    try:
        found = conn.execute("SELECT filename, name, aliases FROM wiki").fetchall()
    finally:
        conn.close()
    assert len({row[0] for row in found}) == len(found), "a page has two rows"
    return {name: (title, aliases) for name, title, aliases in found}


def _first_path(store: StorageFacade, cache: Path, query: str) -> str:
    text = recall_search(store, query, search_backend="vector", cache_dir=cache)
    return text.split("**Path:** ", 1)[1].split("\n", 1)[0]


def _hashes(cache: Path, manifest: str) -> dict[str, str]:
    return json.loads((cache / manifest).read_text(encoding="utf-8"))["hashes"]


def _args(cache: Path) -> argparse.Namespace:
    return argparse.Namespace(backend=None, cache_dir=cache)


# Each way a command refreshes the index. `run` and `ingest` share the second, `retire`,
# `decay-sweep` and the entity rename the last.
_PATHS: dict[str, Callable[[Any, Path, Path], object]] = {
    "reindex command": lambda store, root, cache: main(
        ["reindex", "--path", str(root), "--cache-dir", str(cache)]
    ),
    "run and ingest": lambda store, root, cache: refresh_index_after_run(store, cache),
    "session-end": lambda store, root, cache: session_end(store, cache_dir=cache),
    "librarian.reindex": lambda store, root, cache: reindex(store, cache_dir=cache),
    "retire and decay-sweep": lambda store, root, cache: rebuild_recall_index(
        store, load_config(root), _args(cache)
    ),
}


@pytest.fixture(params=list(_PATHS))
def refresh(request: pytest.FixtureRequest) -> Callable[[Any, Path, Path], object]:
    return _PATHS[request.param]


# ---------------------------------------------------------------------------
# what a refresh keeps current
# ---------------------------------------------------------------------------


def test_a_new_alias_a_new_name_and_a_deleted_page(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors
) -> None:
    reindex(store, cache_dir=cache)
    assert "target.md" not in _first_path(store, cache, "Rosalind Varga")

    _page(root, "target.md", "Rosalind Ettinger", "Rosalind Varga")
    reindex(store, cache_dir=cache)
    assert "target.md" in _first_path(store, cache, "Rosalind Varga")

    _page(root, "target.md", "Rosalind Imre")
    reindex(store, cache_dir=cache)
    assert "target.md" in _first_path(store, cache, "Rosalind Imre")
    assert search._exact_name_candidates("Rosalind Ettinger", cache) == []

    (root / "wiki" / "target.md").unlink()
    reindex(store, cache_dir=cache)
    assert search._exact_name_candidates("Rosalind Imre", cache) == []
    assert "target.md" not in _first_path(store, cache, "Rosalind Imre")


def test_every_path_creates_and_updates_the_fts5_index(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors, refresh: Callable
) -> None:
    refresh(store, root, cache)
    assert len(vectors.calls) == 1
    assert set(_rows(cache)) == {"target.md", "other.md"}

    _page(root, "target.md", "Rosalind Ettinger", "Rosalind Varga")
    refresh(store, root, cache)
    assert "Rosalind Varga" in _rows(cache)["target.md"][1]


def test_a_refresh_reads_its_settings_once(
    root: Path, cache: Path, vectors: Vectors, caplog: pytest.LogCaptureFixture
) -> None:
    """Two builds, but one warning for a folder that is not there."""
    (root / "athenaeum.yaml").write_text(
        "search_backend: vector\nrecall:\n  extra_intake_roots: [raw/absent]\n", encoding="utf-8"
    )
    counts = []
    for backend in ("fts5", "vector"):
        caplog.clear()
        assert (
            main(["reindex", "--path", str(root), "--cache-dir", str(cache), "--backend", backend])
            == 0
        )
        counts.append(sum("extra_intake_root not found" in r.getMessage() for r in caplog.records))
    assert counts == [1, 1]
    # The check for work says it once and the refresh once, whichever index is behind.
    (cache / "wiki-index.db").unlink()
    with storage.acting_as(RequestContext.system("cli")):
        for change in (lambda: None, lambda: _page(root, "new.md", "Ingrid Solano")):
            change()
            caplog.clear()
            refresh_index_after_run(storage.facade_for(root), cache)
            said = [r for r in caplog.records if "extra_intake_root not found" in r.getMessage()]
            assert len(said) == 2


def test_a_missing_fts5_index_is_built_though_the_vector_index_is_current(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors, refresh: Callable
) -> None:
    """How an install that upgrades looks: a current vector index and nothing beside it."""
    reindex(store, cache_dir=cache)
    (cache / "wiki-index.db").unlink()
    refresh(store, root, cache)
    assert set(_rows(cache)) == {"target.md", "other.md"}


@pytest.mark.parametrize("path", ["run and ingest", "session-end"])
def test_nothing_changed_builds_nothing(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors, path: str
) -> None:
    reindex(store, cache_dir=cache)
    before = (cache / "wiki-index.db").stat().st_mtime_ns
    _PATHS[path](store, root, cache)
    assert len(vectors.calls) == 1
    assert (cache / "wiki-index.db").stat().st_mtime_ns == before


def test_a_reindex_with_nothing_changed_writes_no_row(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors, monkeypatch: pytest.MonkeyPatch
) -> None:
    reindex(store, cache_dir=cache)
    monkeypatch.setattr(search.FTS5Backend, "_row_for", lambda *a, **k: pytest.fail("a row"))
    reindex(store, cache_dir=cache)


def test_both_indexes_hold_the_same_pages(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors, refresh: Callable
) -> None:
    """Extra roots are in; excluded, unembedded, deprecated and private pages are in neither."""
    (root / "athenaeum.yaml").write_text(
        "search_backend: vector\nrecall:\n  extra_intake_roots: [raw/notes]\n"
        "  exclude_globs: ['hidden-*.md']\n",
        encoding="utf-8",
    )
    (root / "raw" / "notes").mkdir(parents=True)
    (root / "raw" / "notes" / "n.md").write_text("---\nname: A Note\n---\n\nx\n", encoding="utf-8")
    _page(root, "hidden-one.md", "Leopold Strand")
    _page(root, "unembedded.md", "Ingrid Solano", extra="embedded: false\n")
    _page(root, "gone.md", "Tobias Wren", extra="deprecated: true\n")
    _page(root, "private.md", "Oda Marchetti", extra="pii: true\n")
    refresh(store, root, cache)
    fts5 = _hashes(cache, "fts5-manifest.json")
    assert fts5 == _hashes(cache, "vector-manifest.json")
    assert set(fts5) == set(_rows(cache)) == {"target.md", "other.md", "notes/n.md"}


def _class_policy(root: Path) -> None:
    """People's pages now live on a surface that is not searched."""
    (root / "athenaeum.yaml").write_text(
        "search_backend: vector\nstorage:\n"
        "  adapters:\n    apart:\n      surface_root: apart\n      backing_store: markdown\n"
        "      corpus_policy:\n        embedded: false\n"
        "  mapping:\n    person: apart\n",
        encoding="utf-8",
    )


def test_a_class_that_is_not_embedded_is_in_neither_index(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors
) -> None:
    (root / "wiki" / "plan.md").write_text("---\nname: A Plan\ntype: note\n---\n\nx\n")
    _class_policy(root)
    refresh_index_after_run(store, cache)
    assert set(_rows(cache)) == set(_hashes(cache, "vector-manifest.json")) == {"plan.md"}


def _rehashed(cache: Path, manifest: str, days_ago: float) -> None:
    path = cache / manifest
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["last_full_rehash_at"] = time.time() - days_ago * 86400
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("due", ["fts5-manifest.json", "vector-manifest.json"])
@pytest.mark.parametrize("change", ["class policy", "same time and size"])
@pytest.mark.parametrize("alone_first", [None, "fts5", "vector"])
def test_a_change_no_stat_shows_settles_in_one_refresh(
    root: Path,
    cache: Path,
    store: StorageFacade,
    due: str,
    change: str,
    alone_first: str | None,
) -> None:
    """Only one index is due its full re-hash; the other must not lag it for a week.

    With the real vector build: what it reads again is the point."""
    pytest.importorskip("chromadb", exc_type=ImportError)
    reindex(store, cache_dir=cache)
    for manifest in ("fts5-manifest.json", "vector-manifest.json"):
        _rehashed(cache, manifest, 8 if manifest == due else 1)
    page = root / "wiki" / "target.md"
    if change == "class policy":
        _class_policy(root)
    else:
        stat = page.stat()
        page.write_text(page.read_text(encoding="utf-8").replace("Rosalind", "Rosamund"))
        os.utime(page, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    if alone_first == "fts5":  # as the session-start script does
        search.refresh_search_indexes(store, cache, backend="fts5")
    elif alone_first == "vector":  # as `remember` does
        search.build_vector_index(store, cache, **search._build_settings(store, load_config(root)))
    config = load_config(root)

    def pending() -> int | None:
        return search.reindex_would_change(store, cache_dir=cache, config=config, backend=None)

    refresh_index_after_run(store, cache)
    assert pending() == 0
    assert _hashes(cache, "fts5-manifest.json") == _hashes(cache, "vector-manifest.json")
    if change == "class policy":
        assert _rows(cache) == {}
    else:
        assert _rows(cache)["target.md"][0] == "Rosamund Ettinger"


@pytest.mark.parametrize("path", ["run and ingest", "session-end"])
def test_an_fts5_build_that_keeps_failing_does_not_rerun_the_vector_build(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors, path: str
) -> None:
    with pytest.MonkeyPatch.context() as patched:
        _break_fts5(patched)
        for _ in range(3):
            _PATHS[path](store, root, cache)
    assert len(vectors.calls) == 1
    result = _PATHS[path](store, root, cache)
    assert len(vectors.calls) == 1 and set(_rows(cache)) == {"target.md", "other.md"}
    if path == "session-end":
        assert (result.reindexed, result.reindex_pages, result.backend) == (True, 2, "fts5")


# ---------------------------------------------------------------------------
# the backend asked for
# ---------------------------------------------------------------------------


def test_backend_fts5_builds_that_index_alone(root: Path, cache: Path, vectors: Vectors) -> None:
    args = ["reindex", "--path", str(root), "--cache-dir", str(cache), "--backend"]
    assert main([*args, "fts5"]) == 0
    assert vectors.calls == [] and _rows(cache)
    (cache / "wiki-index.db").unlink()
    assert main([*args, "vector"]) == 0
    assert len(vectors.calls) == 1 and _rows(cache)


def test_as_of_gives_both_builds_the_date(root: Path, cache: Path, vectors: Vectors) -> None:
    _page(root, "then.md", "Ingrid Solano", extra="valid_until: 2024-06-01\n")
    args = ["reindex", "--path", str(root), "--cache-dir", str(cache), "--as-of", "2024-01-01"]
    assert main(args) == 0
    assert str(vectors.calls[0]["as_of"]) == "2024-01-01"
    assert "then.md" in _rows(cache)
    assert main(args[:-2]) == 0
    assert "then.md" not in _rows(cache)


def test_without_chromadb_the_fts5_index_is_built_once(
    root: Path,
    cache: Path,
    store: StorageFacade,
    vectors: Vectors,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vectors.raises = ImportError("no chromadb")
    builds: list[object] = []
    real = search.build_fts5_index
    monkeypatch.setattr(
        search, "build_fts5_index", lambda *a, **k: builds.append(k) or real(*a, **k)
    )
    assert reindex(store, cache_dir=cache) == ("fts5", 2)
    assert len(builds) == 1

    def broken(*args: object, **kwargs: object) -> int:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(search, "build_fts5_index", broken)
    with pytest.raises(sqlite3.OperationalError):  # then no index at all was refreshed
        reindex(store, cache_dir=cache)


# ---------------------------------------------------------------------------
# failures
# ---------------------------------------------------------------------------


def _break_fts5(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object, **kwargs: object) -> int:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(search, "build_fts5_index", broken)


def test_a_failing_fts5_build_is_logged_once_and_changes_nothing_else(
    root: Path,
    cache: Path,
    vectors: Vectors,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    args = ["reindex", "--path", str(root), "--cache-dir", str(cache)]
    with monkeypatch.context() as patched, caplog.at_level(logging.WARNING):
        _break_fts5(patched)
        assert main(args) == 0
    logged = [r for r in caplog.records if "FTS5 index was not refreshed" in r.getMessage()]
    assert len(logged) == 1
    assert set(_hashes(cache, "vector-manifest.json")) == {"target.md", "other.md"}
    assert index_rebuild_marker.read_marker(cache) is None
    assert not (cache / "wiki-index.db").exists()


def test_the_next_refresh_retries_a_failed_fts5_build(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors, refresh: Callable
) -> None:
    with pytest.MonkeyPatch.context() as patched:
        _break_fts5(patched)
        refresh(store, root, cache)
    refresh(store, root, cache)
    assert set(_rows(cache)) == {"target.md", "other.md"}


def test_a_failed_or_killed_vector_build_leaves_a_current_fts5_index(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors
) -> None:
    for error in (RuntimeError("out of memory"), KeyboardInterrupt()):
        _page(root, "target.md", "Rosalind Ettinger", f"Rosalind {type(error).__name__}")
        vectors.raises = error
        with pytest.raises(type(error)):
            reindex(store, cache_dir=cache)
        assert type(error).__name__ in _rows(cache)["target.md"][1]
        assert not (cache / "vector-manifest.json").exists()
    vectors.raises = None
    refresh_index_after_run(store, cache)
    assert _hashes(cache, "vector-manifest.json") == _hashes(cache, "fts5-manifest.json")


def test_a_deferred_vector_rebuild_still_refreshes_fts5(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors
) -> None:
    """Session end leaves the slow rebuild to the nightly run, and its marker standing."""
    reindex(store, cache_dir=cache)
    manifest = cache / "vector-manifest.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**payload, "metadata_schema_version": 1}), encoding="utf-8")
    _page(root, "target.md", "Rosalind Ettinger", "Rosalind Varga")

    session_end(store, cache_dir=cache, dry_run=True)
    assert "Varga" not in _rows(cache)["target.md"][1]
    result = session_end(store, cache_dir=cache)
    assert result.full_rebuild_deferred and len(vectors.calls) == 1
    assert "Rosalind Varga" in _rows(cache)["target.md"][1]
    assert index_rebuild_marker.read_marker(cache) is not None


def test_a_repair_of_the_vector_index_leaves_fts5_incremental(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[bool] = []
    monkeypatch.setattr(
        search, "build_fts5_index", lambda *a, **k: asked.append(k["incremental"]) or 0
    )
    search.refresh_search_indexes(store, cache, force_full=True)
    search.refresh_search_indexes(store, cache, incremental=False)
    assert asked == [True, False]
    assert [call["incremental"] for call in vectors.calls] == [False, False]


# ---------------------------------------------------------------------------
# the FTS5 file itself
# ---------------------------------------------------------------------------


def test_a_full_build_that_fails_keeps_the_rows_and_vouches_for_nothing(
    root: Path, cache: Path, store: StorageFacade, monkeypatch: pytest.MonkeyPatch
) -> None:
    search.build_fts5_index(store, cache)
    with monkeypatch.context() as patched:
        patched.setattr(search.FTS5Backend, "_INSERT_SQL", "INSERT INTO nowhere VALUES (?)")
        with pytest.raises(sqlite3.Error):
            search.build_fts5_index(store, cache, incremental=False)
    assert set(_rows(cache)) == {"target.md", "other.md"}
    assert not (cache / "fts5-manifest.json").exists()


def test_a_build_killed_before_its_manifest_is_redone_without_double_rows(
    root: Path, cache: Path, store: StorageFacade
) -> None:
    search.build_fts5_index(store, cache)
    manifest = cache / "fts5-manifest.json"
    before = manifest.read_bytes()
    _page(root, "new.md", "Ingrid Solano")
    search.build_fts5_index(store, cache)
    manifest.write_bytes(before)
    assert search.build_fts5_index(store, cache) == 3
    assert set(_rows(cache)) == {"target.md", "other.md", "new.md"}


@pytest.mark.parametrize("now", ["deleted", "private"])
def test_a_row_no_manifest_names_leaves_with_its_page(
    root: Path, cache: Path, store: StorageFacade, now: str
) -> None:
    """A build killed before its manifest indexed the page; then the page went."""
    search.build_fts5_index(store, cache)
    manifest = cache / "fts5-manifest.json"
    before = manifest.read_bytes()
    page = _page(root, "new.md", "Ingrid Solano")
    search.build_fts5_index(store, cache)
    manifest.write_bytes(before)
    if now == "deleted":
        page.unlink()
    else:
        _page(root, "new.md", "Ingrid Solano", extra="pii: true\n")
    assert search.build_fts5_index(store, cache) == 2
    assert set(_rows(cache)) == {"target.md", "other.md"}


_OTHER_PROCESS = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(_SRC.parent)!r})
from athenaeum import search, storage
from athenaeum.request_context import RequestContext
root, cache, wait = Path(sys.argv[1]), Path(sys.argv[2]), float(sys.argv[3])
config = {{"storage": {{"history": "none"}}}}
print("started", flush=True)
with storage.acting_as(RequestContext.system("cli")):
    store = storage.open_facade(config, root)
    try:
        print(search.FTS5Backend().build_index(store, cache, lock_wait=wait))
    except search.IndexBusy:
        print("busy")
"""


def _build_elsewhere(root: Path, cache: Path, wait: float) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", _OTHER_PROCESS, str(root), str(cache), str(wait)],
        stdout=subprocess.PIPE,
        text=True,
    )


@pytest.mark.parametrize("change", ["added", "redacted", "confidential"])
def test_a_build_in_another_process_waits_and_the_newest_pages_win(
    root: Path, cache: Path, store: StorageFacade, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The first build has read the pages when they change and a second build starts."""
    search.build_fts5_index(store, cache)
    page = _page(root, "target.md", "Rosalind Ettinger", extra="access: open\n")
    page.write_text(page.read_text(encoding="utf-8") + "555-0100\n", encoding="utf-8")
    others: list[subprocess.Popen[str]] = []
    real = search.FTS5Backend._row_for

    def row_for(*args: Any, **kwargs: Any) -> Any:
        if not others:
            if change == "added":
                _page(root, "new.md", "Ingrid Solano")
            elif change == "redacted":
                _page(root, "target.md", "Rosalind Ettinger", extra="access: open\n")
            else:
                _page(root, "target.md", "Rosalind Ettinger", extra="access: confidential\n")
            others.append(_build_elsewhere(root, cache, 30))
            assert others[0].stdout is not None
            assert others[0].stdout.readline() == "started\n"
            with pytest.raises(subprocess.TimeoutExpired):
                others[0].wait(timeout=1.5)
        return real(*args, **kwargs)

    monkeypatch.setattr(search.FTS5Backend, "_row_for", staticmethod(row_for))
    search.build_fts5_index(store, cache)
    assert others[0].communicate(timeout=60)[0] == ("3\n" if change == "added" else "2\n")

    rows = _rows(cache)
    assert set(rows) == set(_hashes(cache, "fts5-manifest.json"))
    assert ("new.md" in rows) == (change == "added")
    conn = sqlite3.connect(cache / "wiki-index.db")
    body, audience = conn.execute(
        "SELECT body, audience FROM wiki WHERE filename = 'target.md'"
    ).fetchone()
    conn.close()
    assert ("555-0100" in body) == (change == "added")
    if change == "confidential":
        page_now = parse_frontmatter(page.read_text(encoding="utf-8"))[0]
        assert audience == audience_index_string(page_now)


def test_nobody_disturbs_a_live_commit(root: Path, cache: Path, store: StorageFacade) -> None:
    """A reader here closes the file, which drops this process's own locks on it; then
    another process reads, and another wants to build."""
    search.build_fts5_index(store, cache)
    before = (cache / "fts5-manifest.json").read_bytes()
    reader = (
        f"import sys; sys.path.insert(0, {str(_SRC.parent)!r})\n"
        "from athenaeum import search\nfrom pathlib import Path\n"
        "print(search._exact_name_candidates('Rosalind Ettinger', Path(sys.argv[1])))"
    )
    with search._fts5_build_lock(cache, 0):
        writer = local.sqlite("wiki_index", cache_dir=cache)
        writer.execute("PRAGMA cache_size = 1")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("CREATE TABLE big (b)")
        for _ in range(300):
            writer.execute("INSERT INTO big VALUES (?)", (os.urandom(4000),))
        journal = cache / "wiki-index.db-journal"
        assert journal.exists()
        here = threading.Thread(target=lambda: search._exact_name_candidates("x y", cache))
        here.start()
        here.join()
        subprocess.run([sys.executable, "-c", reader, str(cache)], check=True, timeout=60)
        said = _build_elsewhere(root, cache, 0.2).communicate(timeout=60)[0]
        assert said == "started\nbusy\n"
        assert journal.exists()
        writer.execute("COMMIT")
        assert writer.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        writer.close()
    assert set(_rows(cache)) == {"target.md", "other.md"}
    assert (cache / "fts5-manifest.json").read_bytes() == before


def test_a_refresh_that_finds_the_lock_taken_records_nothing(
    root: Path,
    cache: Path,
    store: StorageFacade,
    vectors: Vectors,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reindex(store, cache_dir=cache)
    _page(root, "new.md", "Ingrid Solano")
    files = ("fts5-manifest.json", "vector-manifest.json", "wiki-index.db")
    before = {name: (cache / name).read_bytes() for name in files}
    monkeypatch.setitem(search.FTS5Backend.build_index.__kwdefaults__, "lock_wait", 0.0)
    monkeypatch.setattr("athenaeum.enumeration.FTS5_TOOL_LOCK_WAIT_SEC", 0.0)
    with search._fts5_build_lock(cache, 0):
        assert main(["reindex", "--path", str(root), "--cache-dir", str(cache)]) == 75
        assert "another process is building" in capsys.readouterr().err
        refresh_index_after_run(store, cache)
        with pytest.raises(ValueError, match="listing is not available") as refused:
            enumerate_entities(store, cache, entity_type="person", known_classes={"person"})
        assert str(cache) not in str(refused.value)  # a remote caller reads this
    assert {name: (cache / name).read_bytes() for name in files} == before
    assert len(vectors.calls) == 1
    refresh_index_after_run(store, cache)
    assert "new.md" in _rows(cache)


_KILLED_COMMIT = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA cache_size = 1")
conn.execute("BEGIN IMMEDIATE")
conn.execute("DELETE FROM wiki")
conn.execute("CREATE TABLE big (b)")
conn.executemany("INSERT INTO big VALUES (?)", ((os.urandom(4000),) for _ in range(200)))
os.kill(os.getpid(), 9)
"""


def test_the_next_build_undoes_the_commit_of_a_killed_writer(
    root: Path, cache: Path, store: StorageFacade
) -> None:
    search.build_fts5_index(store, cache)
    db, journal = cache / "wiki-index.db", cache / "wiki-index.db-journal"
    subprocess.run([sys.executable, "-c", _KILLED_COMMIT, str(db)], timeout=60)
    torn = db.read_bytes()
    assert search._exact_name_candidates("Rosalind Ettinger", cache) == []
    assert journal.exists() and db.read_bytes() == torn  # a reader repairs nothing
    assert "did not finish" in (search.fts5_behind_vector(cache) or "")
    config = {"search_backend": "fts5"}
    assert search.reindex_would_change(store, cache_dir=cache, config=config, backend=None)
    search.build_fts5_index(store, cache)
    assert not journal.exists() and set(_rows(cache)) == {"target.md", "other.md"}


@pytest.mark.parametrize("changed", [False, True])
def test_a_session_end_repairs_the_index_a_killed_build_left(
    root: Path, cache: Path, store: StorageFacade, changed: bool
) -> None:
    """With ``fts5`` there is no other index, and a session end puts full rebuilds off
    (athenaeum#4447)."""
    (root / "athenaeum.yaml").write_text("search_backend: fts5\n", encoding="utf-8")

    def recall(query: str) -> str:
        return recall_search(store, query, search_backend="fts5", cache_dir=cache)

    session_end(store, cache_dir=cache)
    assert "target.md" in recall("Rosalind Ettinger")
    db = cache / "wiki-index.db"
    killed = subprocess.run([sys.executable, "-c", _KILLED_COMMIT, str(db)], timeout=60)
    assert killed.returncode == -9
    assert "No wiki pages matched" in recall("Rosalind Ettinger")
    if changed:
        _page(root, "new.md", "Ingrid Solano")
    done = session_end(store, cache_dir=cache)
    assert done.full_rebuild_deferred is None and done.reindexed == changed
    assert index_rebuild_marker.read_marker(cache) is None
    assert "target.md" in recall("Rosalind Ettinger")
    assert ("new.md" in recall("Ingrid Solano")) == changed


def test_a_session_end_leaves_a_running_commit_alone(
    root: Path, cache: Path, store: StorageFacade
) -> None:
    search.build_fts5_index(store, cache)
    with search._fts5_build_lock(cache, 0):
        journal = cache / "wiki-index.db-journal"
        journal.write_bytes(b"in use")
        search.undo_killed_commit(cache)
        assert journal.read_bytes() == b"in use"


@pytest.mark.parametrize("where", ["wiki", "raw/notes"])
def test_a_note_refreshed_twice_has_one_row(
    root: Path, cache: Path, store: StorageFacade, where: str
) -> None:
    (root / "athenaeum.yaml").write_text(
        "search_backend: fts5\nrecall:\n  extra_intake_roots: [raw/notes]\n", encoding="utf-8"
    )
    (root / "raw" / "notes").mkdir(parents=True)
    note = root / where / "note.md"
    name = "note.md" if where == "wiki" else "notes/note.md"

    def refresh(title: str, extra: str = "") -> dict[str, tuple[str, str]]:
        note.write_text(f"---\nname: {title}\n{extra}---\n\nx\n", encoding="utf-8")
        _refresh_extra_root_index(
            "fts5", store=store, cache_dir=cache, config=load_config(root), written=note
        )
        return _rows(cache)  # refuses two rows for one page

    reindex(store, cache_dir=cache)
    assert refresh("First Title")[name][0] == "First Title"
    assert refresh("Second Longer Title")[name][0] == "Second Longer Title"
    reindex(store, cache_dir=cache)
    assert _rows(cache)[name][0] == "Second Longer Title"
    assert name not in refresh("Second Longer Title", "pii: true\n")
    assert set(_hashes(cache, "fts5-manifest.json")) == {"target.md", "other.md"}


def test_a_listing_keeps_the_globs_out_of_the_index_and_lists_the_same(
    root: Path, cache: Path, store: StorageFacade
) -> None:
    notes = root / "notes"
    notes.mkdir()
    for folder, name in ((root / "wiki", "hidden-one.md"), (notes, "hidden-two.md")):
        text = f"---\nuid: {name[:-3]}\nname: Leopold {name[7:-3]}\ntype: person\n---\n\nx\n"
        (folder / name).write_text(text, encoding="utf-8")
    ended = "valid_until: '2018-12-31'\n"
    _page(root, "target.md", "Rosalind Ettinger", extra="uid: target\n")
    _page(root, "other.md", "Quentin Abara", extra="uid: other\n")
    _page(root, "hidden-ended.md", "Greta Lund", extra=f"uid: hidden-ended\n{ended}")
    _page(root, "ended.md", "Oskar Lund", extra=f"uid: ended\n{ended}")

    def names(config: dict[str, Any] | None) -> set[str]:
        found = enumerate_entities(
            store,
            cache,
            entity_type="person",
            known_classes={"person"},
            indexed_roots=[notes],
            config=config,
            limit=0,
        )
        return {hit["name"] for hit in found.hits}

    listed = {"Rosalind Ettinger", "Quentin Abara", "Leopold one", "Leopold two", "Oskar Lund"}
    assert names(None) == listed | {"Greta Lund"}
    indexed = {"target.md", "other.md"}
    # An ended page the globs leave out was not listed before either.
    assert names({"recall": {"exclude_globs": ["*hidden-*"]}}) == listed
    assert set(_rows(cache)) == indexed == set(_hashes(cache, "fts5-manifest.json"))
    assert names({"recall": {"include_globs": ["target.md", "other.md"]}}) == listed - {
        "Oskar Lund"
    }
    assert set(_rows(cache)) == indexed


@pytest.mark.parametrize("backend", ["fts5", "vector"])
def test_remember_indexes_the_note_and_nothing_else(
    root: Path, cache: Path, store: StorageFacade, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    pytest.importorskip("chromadb", exc_type=ImportError)
    (root / "athenaeum.yaml").write_text(
        f"search_backend: {backend}\nrecall:\n  extra_intake_roots: [raw/notes]\n"
        "  exclude_globs: ['hidden-*', '*secret*']\n",
        encoding="utf-8",
    )
    _page(root, "hidden-one.md", "Leopold Strand")
    notes = root / "raw" / "notes"
    notes.mkdir(parents=True)
    reindex(store, cache_dir=cache)
    _page(root, "pending.md", "Ingrid Solano")
    manifest = f"{backend}-manifest.json"
    search._mark_unindexed(cache / manifest, ["other.md"])  # what a failed build leaves
    listed: list[object] = []
    real = search._scan_surface

    def scan(*args: Any, **kwargs: Any) -> Any:
        listed.append(kwargs.get("names"))
        return real(*args, **kwargs)

    monkeypatch.setattr(search, "_scan_surface", scan)
    for name in ("n1.md", "n2.md", "n3.md", "secret.md"):
        note = notes / name
        note.write_text(f"---\nname: Note {name}\n---\n\nx\n", encoding="utf-8")
        _refresh_extra_root_index(
            backend, store=store, cache_dir=cache, config=load_config(root), written=note
        )
    assert listed and None not in listed  # no folder was listed
    found = _hashes(cache, manifest)
    notes_in = {"notes/n1.md", "notes/n2.md", "notes/n3.md"}
    assert set(found) == {"target.md", "other.md", *notes_in}
    assert found["other.md"] == ""  # still owed to the next refresh
    monkeypatch.undo()
    reindex(store, cache_dir=cache)
    found = _hashes(cache, manifest)
    assert set(found) == {"target.md", "other.md", "pending.md", *notes_in}
    assert found["other.md"]


def test_readers_never_see_a_half_built_index(
    root: Path, cache: Path, store: StorageFacade
) -> None:
    for i in range(300):
        _page(root, f"p{i}.md", f"Person Number{i}")
    search.build_fts5_index(store, cache)
    seen: set[int] = set()
    errors: list[Exception] = []
    done = threading.Event()

    def read() -> None:
        while not done.is_set():
            try:
                conn = local.sqlite("wiki_index", cache_dir=cache, read_only=True)
                try:
                    seen.add(conn.execute("SELECT count(*) FROM wiki").fetchone()[0])
                finally:
                    conn.close()
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

    reader = threading.Thread(target=read)
    reader.start()
    try:
        for _ in range(5):
            search.build_fts5_index(store, cache, incremental=False)
    finally:
        done.set()
        reader.join()
    assert errors == [] and seen == {302}


def test_a_replaced_file_keeps_nothing_and_a_broken_one_is_replaced(
    root: Path, cache: Path, store: StorageFacade
) -> None:
    _page(root, "target.md", "Rosalind Ettinger", "Zanzibarova")
    search.build_fts5_index(store, cache)
    db = cache / "wiki-index.db"
    assert b"Zanzibarova" in db.read_bytes()
    _page(root, "target.md", "Rosalind Ettinger")
    search.build_fts5_index(store, cache, incremental=False)
    assert b"Zanzibarova" not in db.read_bytes()
    db.write_bytes(b"not a database" * 500)
    search.build_fts5_index(store, cache)
    assert set(_rows(cache)) == {"target.md", "other.md"}


def test_a_replacement_gives_up_on_a_reader_that_stays(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local, "_REPLACE_WAIT_SEC", 0.0)
    with local.sqlite_replace("wiki_index", cache_dir=cache) as conn:
        conn.execute("CREATE TABLE t AS SELECT 1 AS n UNION SELECT 2")
    holder = sqlite3.connect(cache / "wiki-index.db")
    cursor = holder.execute("SELECT n FROM t")
    cursor.fetchone()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        with local.sqlite_replace("wiki_index", cache_dir=cache) as conn:
            conn.execute("CREATE TABLE other (n)")
    assert cursor.fetchone() == (2,)
    holder.close()


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def _finding(root: Path, cache: Path) -> doctor.CheckResult:
    return doctor.check_exact_name_index(cache, load_config(root))


def _age(cache: Path, seconds: float) -> None:
    when = time.time_ns() - int(seconds * 1e9)
    local.set_mtime("wiki_index", when, cache_dir=cache)


def test_doctor_reports_a_missing_and_a_stale_fts5_index(
    root: Path, cache: Path, store: StorageFacade, vectors: Vectors
) -> None:
    assert _finding(root, cache).status == "ok"  # nothing built yet: `search_index` says so
    reindex(store, cache_dir=cache)
    assert _finding(root, cache).status == "ok"
    _age(cache, 86400)
    assert _finding(root, cache).status == "ok"  # old, but the pages are the same

    _page(root, "target.md", "Rosalind Ettinger", "Rosalind Varga")
    # The vector index alone, as an older version refreshed it.
    vectors.build(store, cache, **search._build_settings(store, load_config(root)))
    stale = _finding(root, cache)
    assert stale.status == "warn" and "older than the vector index" in stale.detail
    assert "1 page(s)" in stale.detail and "reindex" in stale.fix

    with pytest.MonkeyPatch.context() as patched:
        _break_fts5(patched)
        reindex(store, cache_dir=cache)
    assert "did not finish" in _finding(root, cache).detail
    assert set(_rows(cache)) == {"target.md", "other.md"}  # the old rows still answer
    (cache / "wiki-index.db").unlink()
    missing = _finding(root, cache)
    assert missing.status == "warn" and "there is no FTS5 index" in missing.detail

    (root / "athenaeum.yaml").write_text("search_backend: fts5\n", encoding="utf-8")
    assert _finding(root, cache).status == "ok"


# ---------------------------------------------------------------------------
# one implementation
# ---------------------------------------------------------------------------


def test_no_other_module_builds_one_index_by_itself() -> None:
    """A command that called one builder is how the FTS5 index was left behind."""
    calls = re.compile(r"\bbuild_(?:fts5|vector)_index\(")
    found = {
        str(path.relative_to(_SRC))
        for path in _SRC.rglob("*.py")
        if calls.search(path.read_text(encoding="utf-8"))
    }
    assert found == {"search.py", "off_corpus.py"}  # the latter builds its own shard's two


@pytest.mark.parametrize("script", ["rebuild-index.sh", "session-start-recall.sh"])
def test_a_script_newer_than_the_package_says_so_in_one_line(
    root: Path, tmp_path: Path, script: str
) -> None:
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    home = tmp_path.with_name(tmp_path.name + "-home")
    home.mkdir()
    python = home / "older-python"
    python.write_text(
        f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(_SRC.parent)!r})\n"
        "code, args = sys.argv[2], sys.argv[3:]\n"
        "import athenaeum.search\ndel athenaeum.search.refresh_search_indexes\n"
        "sys.argv = ['-c', *args]\n"
        "exec(compile(code, '<hook>', 'exec'), {'__name__': '__main__'})\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    cache = home / "cache"
    done = subprocess.run(
        ["bash", str(_SRC.parents[1] / "examples" / "claude-code" / script)],
        env=child_environ({
            "HOME": str(home),
            "PATH": os.environ.get("PATH", ""),
            "KNOWLEDGE_ROOT": str(root),
            "ATHENAEUM_CACHE_DIR": str(cache),
            "ATHENAEUM_PYTHON": str(python),
            "ATHENAEUM_HOOK_BUDGET_SECONDS": "60",
            "ATHENAEUM_TEST_NO_AUTOFORK": "1",
        }),
        capture_output=True,
        text=True,
        timeout=120,
    )
    said = done.stdout
    if script == "rebuild-index.sh":
        assert done.returncode == 1
        said = (cache / "rebuild.log").read_text(encoding="utf-8")
    else:
        assert done.returncode == 0, done.stderr
    assert said.count("needs a newer athenaeum package; upgrade it") == 1
    assert "Traceback" not in said + done.stderr


@pytest.mark.parametrize("backend", ["fts5", "vector"])
@pytest.mark.parametrize("script", ["rebuild-index.sh", "session-start-recall.sh"])
def test_a_hook_script_keeps_never_notes_out_of_the_index(
    root: Path, tmp_path: Path, script: str, backend: str
) -> None:
    """The scripts build as the hook: with no caller the policy is unreadable and ignored."""
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    schema = root / "wiki" / "_schema"
    schema.mkdir(parents=True, exist_ok=True)
    (schema / "relevance-policy.md").write_text(
        "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n| never | person | | |\n",
        encoding="utf-8",
    )
    notes = root / "raw" / "claude-session"
    notes.mkdir(parents=True, exist_ok=True)
    for kind, word in (("person", "quokkanever"), ("concept", "quokkakept")):
        (notes / f"20261228T000000Z-{kind[:4]}0001.md").write_text(
            f"---\ntype: {kind}\nname: {word}\n---\n{word}\n", encoding="utf-8"
        )
    (root / "athenaeum.yaml").write_text(f"search_backend: {backend}\n", encoding="utf-8")
    home = tmp_path.with_name(tmp_path.name + "-home")
    home.mkdir()
    said = home / "said"
    # The vector build is replaced by a scan of the same records: no model is loaded.
    python = home / "python"
    python.write_text(
        f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(_SRC.parent)!r})\n"
        "if sys.argv[1] != '-c':\n"
        "    import os; os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
        "code, args = sys.argv[2], sys.argv[3:]\n"
        "from athenaeum import search\n"
        "real = search.refresh_search_indexes\n"
        "def spy(store, cache, *, backend, wiki_location, **kw):\n"
        "    read = search._load_intake_relevance_policy(store, location=wiki_location)\n"
        f"    with open({str(said)!r}, 'a') as f: print(backend, read.rules is not None, file=f)\n"
        "    kw.pop('lock_wait', None)\n"
        "    return real(store, cache, backend='fts5', wiki_location=wiki_location, **kw)\n"
        "search.refresh_search_indexes = spy\n"
        "sys.argv = ['-c', *args]\n"
        "exec(compile(code, '<hook>', 'exec'), {'__name__': '__main__'})\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    cache = home / "cache"
    command = ["bash", str(_SRC.parents[1] / "examples" / "claude-code" / script)]
    if script == "session-start-recall.sh" and backend == "vector":
        command.append("--run-background-build")  # the hook's own detached vector build
    done = subprocess.run(
        command,
        env=child_environ({
            "HOME": str(home),
            "PATH": os.environ.get("PATH", ""),
            "KNOWLEDGE_ROOT": str(root),
            "SEARCH_BACKEND": backend,
            "ATHENAEUM_CACHE_DIR": str(cache),
            "ATHENAEUM_PYTHON": str(python),
            "ATHENAEUM_HOOK_BUDGET_SECONDS": "60",
            "ATHENAEUM_TEST_NO_AUTOFORK": "1",
        }),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    calls = said.read_text(encoding="utf-8").splitlines()
    assert calls and set(calls) == {f"{backend} True"}
    if backend == "fts5":
        with sqlite3.connect(cache / "wiki-index.db") as db:
            count = "SELECT count(*) FROM wiki WHERE wiki MATCH ?"
            assert db.execute(count, ("quokkakept",)).fetchone() == (1,)
            assert db.execute(count, ("quokkanever",)).fetchone() == (0,)


def test_the_module_loads_by_path_as_older_hook_scripts_load_it() -> None:
    code = (
        "import importlib.util as u, sys\n"
        "s = u.spec_from_file_location('athenaeum.search', sys.argv[1])\n"
        "m = u.module_from_spec(s); s.loader.exec_module(m); m.refresh_search_indexes"
    )
    subprocess.run([sys.executable, "-c", code, str(_SRC / "search.py")], check=True, timeout=60)
