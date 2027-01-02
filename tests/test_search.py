"""Tests for the athenaeum search backends."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest

from athenaeum import embedding
from athenaeum import search as search_module
from athenaeum.models import WikiEntity, parse_frontmatter
from athenaeum.search import (
    FTS5Backend,
    KeywordBackend,
    KeywordScanNotSupportedError,
    SearchBackend,
    VectorBackend,
    _extract_frontmatter_fields,
    build_fts5_index,
    get_backend,
    query_fts5_index,
)
from athenaeum.storage.filestore import FilesystemStore
from tests.env_contract import require
from tests.environ_support import child_environ

_OPENER = None


@pytest.fixture(autouse=True)
def _store_opener(open_test_store):
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


def _store_over(root: Path) -> Any:
    """The real store over *root* (its wiki is ``<root>/wiki``)."""
    return _OPENER(root)


def _cache_beside(tmp_path: Path, name: str = "cache") -> Path:
    """A machine-local cache beside the store root: inside it a real store refuses it."""
    return tmp_path.with_name(f"{tmp_path.name}-{name}")


@pytest.fixture
def wiki_with_pages(tmp_path: Path) -> Path:
    """Create a wiki directory with sample pages for search testing."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()

    (wiki / "lean-startup.md").write_text(
        "---\n"
        "name: Lean Startup\n"
        "tags: [methodology, startup]\n"
        "aliases: [lean, LSM]\n"
        "description: Build-measure-learn methodology\n"
        "---\n\n"
        "The Lean Startup methodology emphasizes validated learning.\n"
    )

    (wiki / "customer-development.md").write_text(
        "---\n"
        "name: Customer Development\n"
        "tags: [methodology, customers]\n"
        "description: Steve Blank's customer development process\n"
        "---\n\n"
        "Customer development is a four-step framework for startups.\n"
    )

    (wiki / "acme-corp.md").write_text(
        "---\n"
        "name: Acme Corp\n"
        "tags: [client, fintech]\n"
        "description: Enterprise client in financial services\n"
        "---\n\n"
        "Acme Corp is a fintech company.\n"
    )

    # Should be skipped (underscore prefix)
    (wiki / "_index.md").write_text("# Index\n")

    return wiki


class TestFTS5Backend:
    def test_satisfies_protocol(self) -> None:
        assert isinstance(FTS5Backend(), SearchBackend)

    def test_build_index(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        count = backend.build_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 3
        assert (cache / "wiki-index.db").is_file()

    def test_build_index_skips_underscore(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        count = backend.build_index(_store_over(wiki_with_pages.parent), cache)
        # _index.md should be excluded
        assert count == 3

    def test_build_index_skips_memory_md_in_wiki_root(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        """A ``MEMORY.md`` directly in the wiki root (not just under an extra
        intake root — see ``TestFTS5ExtraRoots::test_memory_index_excluded``)
        is also excluded, same skip-listed-name rule."""
        (wiki_with_pages / "MEMORY.md").write_text("# MEMORY INDEX\n")
        cache = _cache_beside(tmp_path)
        count = FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 3  # unchanged: MEMORY.md never entered the index

    def test_build_index_creates_cache_dir(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path) / "nonexistent" / "cache"
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        assert cache.is_dir()

    def test_build_index_replaces_existing(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        # Add a page and rebuild
        (wiki_with_pages / "new-page.md").write_text(
            "---\nname: New Page\n---\nNew content.\n"
        )
        count = backend.build_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 4

    def test_query_finds_match(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        results = backend.query("lean startup methodology", cache)
        assert len(results) > 0
        filenames = [r[0] for r in results]
        assert "lean-startup.md" in filenames

    def test_query_no_match(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        results = backend.query("xyznonexistent", cache)
        assert results == []

    def test_query_respects_limit(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        results = backend.query("methodology", cache, n=1)
        assert len(results) <= 1

    def test_query_excludes_filenames(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        results = backend.query(
            "lean startup methodology",
            cache,
            exclude={"lean-startup.md"},
        )
        filenames = [r[0] for r in results]
        assert "lean-startup.md" not in filenames

    def test_query_no_index(self, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path, "empty-cache")
        cache.mkdir()
        backend = FTS5Backend()
        assert backend.query("anything", cache) == []

    def test_query_short_terms_filtered(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        # All terms under 3 chars
        results = backend.query("is an of", cache)
        assert results == []

    def test_query_stopwords_filtered(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        # All terms are stopwords
        results = backend.query("the and they have been", cache)
        assert results == []

    def test_returns_tuples(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        results = backend.query("acme fintech", cache)
        assert len(results) > 0
        fname, name, score = results[0]
        assert isinstance(fname, str)
        assert isinstance(name, str)
        assert isinstance(score, float)


class TestVectorBackend:
    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    def test_satisfies_protocol(self) -> None:
        assert isinstance(VectorBackend(), SearchBackend)

    def test_build_index(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        count = backend.build_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 3
        assert (cache / "wiki-vectors").is_dir()

    def test_build_index_skips_underscore(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        count = backend.build_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 3  # _index.md excluded

    def test_build_index_replaces_existing(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        (wiki_with_pages / "new-page.md").write_text(
            "---\nname: New Page\n---\nNew content.\n"
        )
        count = backend.build_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 4

    def test_build_index_recovers_from_corrupt_vector_dir(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        """Regression: stale/corrupt on-disk state must not break rebuild.

        Reproduces the scenario from issue athenaeum#32 where chromadb's SQLite and
        rust-binding state desynced, causing ``create_collection`` to succeed
        but ``collection.add`` to raise ``NotFoundError``. The fix wipes
        ``vector_dir`` wholesale on each rebuild.
        """
        cache = _cache_beside(tmp_path)
        vector_dir = cache / "wiki-vectors"
        vector_dir.mkdir(parents=True)
        # Garbage that would confuse a freshly-opened PersistentClient
        (vector_dir / "chroma.sqlite3").write_bytes(b"not a sqlite db")
        (vector_dir / "stray-file.bin").write_bytes(b"\x00\x01\x02")

        count = VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 3
        assert vector_dir.is_dir()
        # Garbage was replaced, not merged
        assert not (vector_dir / "stray-file.bin").exists()

    def test_query_finds_match(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        results = backend.query("lean startup methodology", cache)
        assert len(results) > 0
        filenames = [r[0] for r in results]
        assert "lean-startup.md" in filenames

    def test_query_semantic_match(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        # "build measure learn" should match Lean Startup via embeddings
        results = backend.query("build measure learn", cache)
        assert len(results) > 0
        filenames = [r[0] for r in results]
        assert "lean-startup.md" in filenames

    def test_query_respects_limit(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        results = backend.query("methodology", cache, n=1)
        assert len(results) <= 1

    def test_query_excludes_filenames(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        results = backend.query(
            "lean startup methodology",
            cache,
            exclude={"lean-startup.md"},
        )
        filenames = [r[0] for r in results]
        assert "lean-startup.md" not in filenames

    def test_query_no_index(self, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path, "empty-cache")
        cache.mkdir()
        backend = VectorBackend()
        assert backend.query("anything", cache) == []

    def test_returns_tuples(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        backend.build_index(_store_over(wiki_with_pages.parent), cache)
        results = backend.query("fintech company", cache)
        assert len(results) > 0
        fname, name, score = results[0]
        assert isinstance(fname, str)
        assert isinstance(name, str)
        assert isinstance(score, float)

    def test_concurrent_build_index_serializes_chromadb_cache_clear(
        self, wiki_with_pages: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression for issue athenaeum#1816.

        ``chromadb.api.client.SharedSystemClient`` keys its process-global
        ``_identifier_to_system`` cache by persist directory, and
        ``clear_system_cache()`` unconditionally replaces the WHOLE dict --
        not just the caller's own entry. The north-star eval grid runs
        ``--search-backend vector`` with multiple worker threads, each
        calling :meth:`VectorBackend.build_index` for its OWN cache dir
        concurrently. Before the ``_VECTOR_CLIENT_LOCK`` fix, two such
        threads could both be inside their own clear-then-acquire window at
        once: thread A registers its system under
        ``_identifier_to_system[A_path]``, then thread B's concurrent
        ``clear_system_cache()`` wipes the dict (A's entry included), and
        A's subsequent access to ``SharedSystemClient._system`` (a bare
        ``dict[key]``, no ``.get``) raises ``KeyError`` on A's OWN path --
        exactly the opaque ``abort_reason`` this issue reports (a worker's
        own ``wiki-vectors`` cache path as the entire exception message).

        Proven here by making ``clear_system_cache`` linger (a bounded
        sleep widens the race window deterministically) while tracking how
        many threads are inside it at once, from two threads building TWO
        DIFFERENT cache dirs concurrently. Without the lock this test's
        ``max_concurrent`` assertion fails near-certainly (the sleep is
        much longer than the two threads' near-simultaneous start); with
        the lock it is 1 by construction.
        """
        from chromadb.api.client import SharedSystemClient

        real_clear = SharedSystemClient.clear_system_cache
        state_lock = threading.Lock()
        state = {"current": 0, "max_concurrent": 0}

        def tracking_clear() -> None:
            with state_lock:
                state["current"] += 1
                state["max_concurrent"] = max(
                    state["max_concurrent"], state["current"]
                )
            time.sleep(0.05)
            real_clear()
            with state_lock:
                state["current"] -= 1

        monkeypatch.setattr(SharedSystemClient, "clear_system_cache", tracking_clear)

        errors: list[BaseException] = []

        store = _store_over(wiki_with_pages.parent)

        def _build(cache_dir: Path) -> None:
            try:
                VectorBackend().build_index(store, cache_dir)
            except BaseException as exc:  # noqa: BLE001 -- captured, not swallowed
                errors.append(exc)

        threads = [
            threading.Thread(target=_build, args=(_cache_beside(tmp_path, f"cache-{i}"),))
            for i in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert not errors, (
            "concurrent build_index() calls on distinct cache dirs raised: "
            f"{errors!r}"
        )
        assert state["max_concurrent"] == 1, (
            "two threads were inside SharedSystemClient.clear_system_cache() "
            "at once -- _VECTOR_CLIENT_LOCK did not serialize them"
        )


class TestVectorQueryChromadbMissing:
    """Issue athenaeum#1825: ``vector`` is now the shipped default backend, so a
    default install that never ran ``pip install athenaeum[vector]`` must
    still answer a recall. ``VectorBackend.query`` used to call
    ``_get_chromadb()`` unconditionally, so a missing chromadb surfaced as an
    uncaught ``ImportError`` -- a traceback, not a degraded-but-working
    recall. These tests block the ``chromadb`` import (rather than requiring
    it be genuinely uninstalled) so they run in every environment, including
    CI's ``[vector]``-extra install.
    """

    def test_query_falls_back_to_fts5(
        self, wiki_with_pages: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = _cache_beside(tmp_path)
        # An FTS5 index is built unconditionally by session-start-recall.sh
        # in every real deployment regardless of search_backend -- reproduce
        # that here so the fallback has something real to answer from.
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)

        monkeypatch.setitem(sys.modules, "chromadb", None)

        results = VectorBackend().query("lean startup methodology", cache)

        assert len(results) > 0
        filenames = [r[0] for r in results]
        assert "lean-startup.md" in filenames

    def test_query_logs_exactly_one_warning(
        self,
        wiki_with_pages: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        monkeypatch.setitem(sys.modules, "chromadb", None)

        with caplog.at_level("WARNING", logger="athenaeum.search"):
            VectorBackend().query("lean startup methodology", cache)

        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1, warnings
        assert "chromadb" in warnings[0].message

    def test_query_with_no_vector_index_ever_built(
        self, wiki_with_pages: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The common default-install shape: no ``wiki-vectors`` dir at all
        (vector was never buildable), only an FTS5 index. Confirms the
        chromadb check runs BEFORE the ``vector_dir.is_dir()`` short-circuit
        below it, so this shape degrades too, not just a pre-existing (but
        now chromadb-less) vector index.
        """
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert not (cache / "wiki-vectors").is_dir()

        monkeypatch.setitem(sys.modules, "chromadb", None)

        results = VectorBackend().query("lean startup methodology", cache)
        assert len(results) > 0


class TestOnnxruntimeTelemetryDisable:
    """Issue athenaeum#1899: onnxruntime's 1DS telemetry client races its own
    worker thread against interpreter shutdown and aborts a finished process
    with SIGABRT. ``_get_chromadb()`` must call
    ``onnxruntime.disable_telemetry_events()`` early, exactly once per
    process, and must never let a missing/renamed onnxruntime API raise out
    of the vector backend. These tests patch a stub ``onnxruntime`` module
    (or remove it) rather than depending on the real package being
    installed -- same posture as :class:`TestVectorQueryChromadbMissing`
    above for ``chromadb`` itself.
    """

    @pytest.fixture(autouse=True)
    def _reset_ort_telemetry_memo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``_ORT_TELEMETRY_DISABLED`` is process-global module state -- reset
        it before every test in this class so one test's memoized call can't
        mask another's call-count assertion (mirrors ``_reset_ef_memo`` for
        the ``_EF``/``_EF_LOADED`` pair above)."""
        monkeypatch.setattr(embedding, "_ORT_TELEMETRY_DISABLED", False)

    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    def test_get_chromadb_disables_telemetry_once_across_two_calls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[None] = []

        class _StubOrt:
            @staticmethod
            def disable_telemetry_events() -> None:
                calls.append(None)

        monkeypatch.setitem(sys.modules, "onnxruntime", _StubOrt())

        backend = VectorBackend()
        backend._get_chromadb()
        backend._get_chromadb()

        assert len(calls) == 1

    def test_get_chromadb_tolerates_onnxruntime_import_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "onnxruntime", None)

        chromadb_module = VectorBackend()._get_chromadb()

        assert chromadb_module.__name__ == "chromadb"

    def test_get_chromadb_tolerates_disable_telemetry_events_attribute_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _StubOrtMissingApi:
            pass  # no disable_telemetry_events attribute

        monkeypatch.setitem(sys.modules, "onnxruntime", _StubOrtMissingApi())

        chromadb_module = VectorBackend()._get_chromadb()

        assert chromadb_module.__name__ == "chromadb"


class TestOrtTelemetryEnvDefault:
    """Issue athenaeum#1899 (reopened): the effective mitigation is
    ``ORT_DISABLE_TELEMETRY=1`` in the environment before onnxruntime loads.
    The package root sets it with ``setdefault``. Checked in a subprocess,
    because this test process has already imported ``athenaeum``."""

    @staticmethod
    def _env_after_import(env_value: str | None) -> str:
        import os
        import subprocess

        env = child_environ({k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"})
        if env_value is not None:
            env["ORT_DISABLE_TELEMETRY"] = env_value
        out = subprocess.run(
            [
                sys.executable,
                "-c",
                "import os, athenaeum.search; "
                "print(os.environ.get('ORT_DISABLE_TELEMETRY', '<unset>'))",
            ],
            env=child_environ(env),
            capture_output=True,
            text=True,
            check=True,
        )
        return out.stdout.strip()

    def test_package_import_sets_default(self) -> None:
        assert self._env_after_import(None) == "1"

    def test_operator_value_is_not_overridden(self) -> None:
        assert self._env_after_import("0") == "0"

    def test_package_root_does_not_leak_os(self) -> None:
        import athenaeum

        assert "os" not in dir(athenaeum)


class TestHitsFromQueryResults:
    """athenaeum#489 AC3/AC4: hardened parsing of a chromadb query result — no crash on
    a None metadata, and a degenerate flat-score set surfaces explicitly.
    Pure/deterministic, so no chromadb is needed."""

    def test_none_metadata_entry_does_not_crash(self) -> None:
        # AC4: a stale/corrupt collection can return a None metadata entry;
        # `'NoneType' object has no attribute 'get'` must NOT reach the caller.
        from athenaeum.search import _hits_from_query_results

        results = {
            "ids": [["a.md", "b.md"]],
            "metadatas": [[None, {"name": "Bee"}]],
            "distances": [[0.1, 0.9]],
        }
        hits = _hits_from_query_results(results, n=5)
        assert hits == [("a.md", "a", 0.1), ("b.md", "Bee", 0.9)]

    def test_none_metadatas_list_does_not_crash(self) -> None:
        from athenaeum.search import _hits_from_query_results

        results = {
            "ids": [["a.md"]],
            "metadatas": None,
            "distances": [[0.2]],
        }
        hits = _hits_from_query_results(results, n=5)
        assert hits == [("a.md", "a", 0.2)]

    def test_flat_scores_raise_degraded(self) -> None:
        # AC3: six unrelated results all at an identical distance is the
        # degenerate fallback (the pre-reindex `score: 1.5` failure mode).
        from athenaeum.search import DegradedIndexError, _hits_from_query_results

        results = {
            "ids": [[f"c{i}.md" for i in range(6)]],
            "metadatas": [[{"name": f"C{i}"} for i in range(6)]],
            "distances": [[1.5] * 6],
        }
        with pytest.raises(DegradedIndexError, match="degraded"):
            _hits_from_query_results(results, n=5)

    def test_distinct_scores_are_ranked_normally(self) -> None:
        from athenaeum.search import _hits_from_query_results

        results = {
            "ids": [["a.md", "b.md"]],
            "metadatas": [[{"name": "A"}, {"name": "B"}]],
            "distances": [[0.3, 0.7]],
        }
        hits = _hits_from_query_results(results, n=5)
        assert [h[0] for h in hits] == ["a.md", "b.md"]

    def test_single_hit_is_not_treated_as_degraded(self) -> None:
        from athenaeum.search import _hits_from_query_results

        results = {
            "ids": [["only.md"]],
            "metadatas": [[{"name": "Only"}]],
            "distances": [[1.5]],
        }
        hits = _hits_from_query_results(results, n=5)
        assert hits == [("only.md", "Only", 1.5)]

    def test_empty_results(self) -> None:
        from athenaeum.search import _hits_from_query_results

        assert _hits_from_query_results({"ids": [[]]}, 5) == []
        assert _hits_from_query_results({}, 5) == []


class TestReindexUnderLiveServer:
    """athenaeum#489: a long-lived process must observe an out-of-process reindex and
    re-open its stale chromadb handle — no restart, no degraded/None results."""

    def test_build_index_writes_generation_stamp(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        require("vector_backend")
        from athenaeum.search import _VECTOR_DIR, _read_generation

        cache = _cache_beside(tmp_path)
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache, incremental=False)
        gen = _read_generation(cache / _VECTOR_DIR)
        assert gen  # a non-empty token was stamped for readers to observe

    def test_query_reopens_after_out_of_process_reindex(
        self, tmp_path: Path
    ) -> None:
        # Faithful reproduction of the live incident: the reindex runs in a
        # SEPARATE process, so this ("server") process's chromadb SharedSystem
        # cache stays pinned to the pre-reindex collection. Without the athenaeum#489
        # re-open, the second query serves the stale (deleted) page at the
        # degenerate ~1.5 distance; with it, recall reflects the new corpus.
        require("vector_backend")
        import subprocess
        import sys

        cache = _cache_beside(tmp_path)
        wiki = tmp_path / "wiki"
        wiki.mkdir()

        # Issue athenaeum#1091: this subprocess is a genuinely SEPARATE Python
        # process (that's the point of the test — athenaeum#489's out-of-process
        # reindex incident) so pytest's in-process autouse
        # ``_offline_embedding_function`` fixture (tests/conftest.py) never
        # runs in it. Without patching the subprocess's chromadb the same
        # way, it would fall through to a real ONNX model download —
        # reintroducing exactly the network dependency this issue removes
        # from the default suite, just one process removed. Reproduce the
        # patch inline before importing ``VectorBackend`` (``cwd=repo_root``
        # so ``tests.offline_embeddings`` is importable — ``tests/`` is a
        # regular package, see ``tests/__init__.py``).
        repo_root = Path(__file__).resolve().parents[1]

        def reindex_in_subprocess() -> None:
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import pathlib,sys;"
                    "import chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 as _onnx;"
                    "from tests.offline_embeddings import OfflineONNXMiniLMStub;"
                    "_onnx.ONNXMiniLM_L6_V2 = OfflineONNXMiniLMStub;"
                    "from athenaeum.search import VectorBackend;"
                    "from athenaeum import storage;"
                    "from athenaeum.request_context import RequestContext;"
                    "ctx = storage.acting_as(RequestContext.system('cli'));"
                    "ctx.__enter__();"
                    "store = storage.open_facade("
                    "{'storage': {'history': 'none'}},"
                    " pathlib.Path(sys.argv[1]).parent, create=True);"
                    "VectorBackend().build_index("
                    "store, pathlib.Path(sys.argv[2]),"
                    " incremental=False)",
                    str(wiki),
                    str(cache),
                ],
                check=True,
                cwd=str(repo_root),
            )

        (wiki / "a.md").write_text(
            "---\nname: Alpha\ntype: concept\n---\napple orchard harvest cider\n"
        )
        reindex_in_subprocess()

        server = VectorBackend()  # long-lived, like the MCP server process
        first = server.query("apple orchard cider", cache, n=3)
        assert first and first[0][0] == "a.md"  # warms this process's cache

        # Out-of-process reindex replaces the corpus entirely.
        (wiki / "a.md").unlink()
        (wiki / "b.md").write_text(
            "---\nname: Beta\ntype: concept\n---\nbanana tropical fruit smoothie\n"
        )
        reindex_in_subprocess()

        # SAME long-lived backend — must reflect the new corpus, not the stale
        # deleted page, and must not crash.
        second = server.query("banana tropical smoothie", cache, n=3)
        assert second and second[0][0] == "b.md"
        assert all(fname != "a.md" for fname, _n, _s in second)


class TestRecallSurfacesDegradedIndex:
    """athenaeum#489 AC3: a DegradedIndexError from the backend surfaces to the recall
    caller as an explicit, actionable message — never as ranked hits."""

    def test_recall_reports_degraded_index(self, tmp_path: Path) -> None:
        import athenaeum.search as search_mod
        from athenaeum.recall_service import _recall_via_backend
        from athenaeum.search import DegradedIndexError

        class _DegradedBackend:
            def query(self, *a, **k):  # type: ignore[no-untyped-def]
                raise DegradedIndexError("all 6 results at identical distance 1.5")

        original = search_mod.get_backend
        search_mod.get_backend = lambda name: _DegradedBackend()  # type: ignore[assignment]
        try:
            out = _recall_via_backend(
                _store_over(tmp_path),
                "spartacus persona",
                5,
                "vector",
                tmp_path,
                [],
            )
        finally:
            search_mod.get_backend = original

        assert "unavailable" in out.lower()
        assert "reindex" in out.lower()


@pytest.fixture
def wiki_and_auto_memory(tmp_path: Path) -> tuple[Path, Path]:
    """Create a wiki + auto-memory intake tree for extra-roots tests.

    Layout mirrors the real shape produced by the auto-memory Phase B
    migration so the tests catch regressions in the actual path pattern
    (``<knowledge>/raw/auto-memory/<scope>/feedback_*.md`` plus a
    ``_unscoped/`` bucket and per-scope ``MEMORY.md`` index files).
    """
    knowledge = tmp_path / "knowledge"
    wiki = knowledge / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "lean-startup.md").write_text(
        "---\nname: Lean Startup\ntags: [methodology]\n"
        "description: Build-measure-learn methodology\n---\n\n"
        "The Lean Startup methodology emphasizes validated learning.\n"
    )

    auto_memory = knowledge / "raw" / "auto-memory"
    scope_a = auto_memory / "-Users-tristankromer-Code"
    scope_a.mkdir(parents=True)
    (scope_a / "feedback_develop_first_flow.md").write_text(
        "---\nname: develop-first flow\ntags: [workflow, git]\n"
        "description: Ship to develop first, promote to staging after CI.\n"
        "---\n\n"
        "When shipping changes, always merge to the develop branch first. "
        "Promotion to staging happens via the ref API after CI is green.\n"
    )
    # Per-scope MEMORY.md index — must be excluded (filename pattern)
    (scope_a / "MEMORY.md").write_text(
        "# MEMORY INDEX\n\n- [develop-first flow](feedback_develop_first_flow.md)\n"
    )

    unscoped = auto_memory / "_unscoped"
    unscoped.mkdir()
    (unscoped / "feedback_bayesian_is_a_prompt.md").write_text(
        "---\nname: bayesian prompt\ntags: [prompting]\n---\n\n"
        "Framing prompts as bayesian prior updates tightens outputs.\n"
    )

    # Non-markdown file (migration log) — must be skipped
    (auto_memory / "_migration-log.jsonl").write_text(
        '{"ts": "2026-04-21T00:00:00Z", "action": "migrated"}\n'
    )

    return wiki, auto_memory


class TestFTS5ExtraRoots:
    """Extra-root intake coverage for the FTS5 backend."""

    def test_indexes_auto_memory_files(
        self, wiki_and_auto_memory: tuple[Path, Path], tmp_path: Path
    ) -> None:
        wiki, auto_memory = wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        count = FTS5Backend().build_index(
            _store_over(wiki.parent),
            cache,
            indexed_roots=[auto_memory],
        )
        # wiki: 1, scope_a feedback: 1, _unscoped: 1 = 3
        assert count == 3

    def test_recall_finds_auto_memory_topic(
        self, wiki_and_auto_memory: tuple[Path, Path], tmp_path: Path
    ) -> None:
        """Acceptance: a known auto-memory topic resolves via recall."""
        wiki, auto_memory = wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki.parent), cache, indexed_roots=[auto_memory])
        results = backend.query("develop first flow", cache, n=5)
        filenames = [r[0] for r in results]
        # Indexed as <root_name>/<relpath_posix>
        assert (
            "auto-memory/-Users-tristankromer-Code/" "feedback_develop_first_flow.md"
        ) in filenames

    def test_memory_index_excluded(
        self, wiki_and_auto_memory: tuple[Path, Path], tmp_path: Path
    ) -> None:
        """Acceptance: per-scope MEMORY.md is not a recall hit."""
        wiki, auto_memory = wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki.parent), cache, indexed_roots=[auto_memory])
        # Even a targeted MEMORY-flavored query must not surface the index
        results = backend.query("memory index develop", cache, n=10)
        filenames = [r[0] for r in results]
        assert not any(f.endswith("MEMORY.md") for f in filenames)

    def test_unscoped_included(
        self, wiki_and_auto_memory: tuple[Path, Path], tmp_path: Path
    ) -> None:
        """Acceptance: files under ``_unscoped/`` are recall-hittable."""
        wiki, auto_memory = wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki.parent), cache, indexed_roots=[auto_memory])
        results = backend.query("bayesian prompt prompting", cache, n=5)
        filenames = [r[0] for r in results]
        assert any("_unscoped/feedback_bayesian_is_a_prompt.md" in f for f in filenames)

    def test_non_markdown_skipped(
        self, wiki_and_auto_memory: tuple[Path, Path], tmp_path: Path
    ) -> None:
        """JSONL migration log must not enter the markdown index."""
        wiki, auto_memory = wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        count = backend.build_index(_store_over(wiki.parent), cache, indexed_roots=[auto_memory])
        # Count is wiki(1) + scope_a feedback(1) + _unscoped(1) = 3
        # If the JSONL slipped in, count would be 4
        assert count == 3

    def test_missing_extra_root_does_not_raise(self, tmp_path: Path) -> None:
        """A missing extra root is silently dropped, not fatal."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "p.md").write_text("---\nname: P\n---\ncontent\n")
        cache = _cache_beside(tmp_path)
        missing = tmp_path / "does-not-exist"
        count = FTS5Backend().build_index(
            _store_over(wiki.parent),
            cache,
            indexed_roots=[missing],
        )
        assert count == 1

    def test_wiki_entries_still_bare_filename(
        self, wiki_and_auto_memory: tuple[Path, Path], tmp_path: Path
    ) -> None:
        """Wiki entries must keep the bare-filename convention so existing
        recall consumers (and the kept-stable ``wiki/<name>.md`` path
        display) don't regress."""
        wiki, auto_memory = wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        backend = FTS5Backend()
        backend.build_index(_store_over(wiki.parent), cache, indexed_roots=[auto_memory])
        results = backend.query("lean startup methodology", cache, n=5)
        filenames = [r[0] for r in results]
        assert "lean-startup.md" in filenames


class TestVectorExtraRoots:
    """Extra-root intake coverage for the vector backend.

    The vector backend must index auto-memory files under the same
    ``<root_name>/<relpath>`` key scheme as FTS5 so the hybrid recall
    merge in the MCP layer sees one id space. ``MEMORY.md`` is excluded
    and ``_unscoped/`` is included on identical terms.
    """

    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    def test_indexes_auto_memory_files(
        self, wiki_and_auto_memory: tuple[Path, Path], tmp_path: Path
    ) -> None:
        wiki, auto_memory = wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        count = VectorBackend().build_index(
            _store_over(wiki.parent),
            cache,
            indexed_roots=[auto_memory],
        )
        assert count == 3

    def test_recall_finds_auto_memory_topic(
        self, wiki_and_auto_memory: tuple[Path, Path], tmp_path: Path
    ) -> None:
        wiki, auto_memory = wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        backend.build_index(_store_over(wiki.parent), cache, indexed_roots=[auto_memory])
        results = backend.query("develop first flow", cache, n=5)
        filenames = [r[0] for r in results]
        assert any(f.endswith("feedback_develop_first_flow.md") for f in filenames)

    def test_memory_index_excluded(
        self, wiki_and_auto_memory: tuple[Path, Path], tmp_path: Path
    ) -> None:
        wiki, auto_memory = wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        backend.build_index(_store_over(wiki.parent), cache, indexed_roots=[auto_memory])
        results = backend.query("memory index develop", cache, n=10)
        filenames = [r[0] for r in results]
        assert not any(f.endswith("MEMORY.md") for f in filenames)


class TestGetBackend:
    def test_fts5(self) -> None:
        assert isinstance(get_backend("fts5"), FTS5Backend)

    def test_vector(self) -> None:
        assert isinstance(get_backend("vector"), VectorBackend)

    def test_unknown(self) -> None:
        with pytest.raises(KeyError, match="unknown"):
            get_backend("unknown")


class TestKeywordBackend:
    def test_satisfies_protocol(self) -> None:
        """The third implementer, asserted alongside the other two
        (issue athenaeum#1473).

        Ordinarily redundant with mypy, which covers conformance through the
        ``_BACKENDS: dict[str, type[SearchBackend]]`` annotation. Worth a
        runtime assertion here specifically because the athenaeum#1471 parity
        defect was KeywordBackend-shaped: ``reindex`` maps every non-``vector``
        backend name to fts5, so ``search_backend: keyword`` is the one config
        under which the preview and the build resolve different classes, and
        this is the one implementer that had no runtime check behind it.
        """
        assert isinstance(KeywordBackend(), SearchBackend)


# ---------------------------------------------------------------------------
# Tombstone / per-page ``embedded: false`` override (issue athenaeum#716) —
# "excluded from every index" tested separately per backend, per the lane
# brief: a test that only proves the renderer hides a tombstone does not
# discharge this criterion, so every test below drives a BACKEND directly
# (build + query / scan), never a render-layer helper.
# ---------------------------------------------------------------------------


def _write_tombstone(wiki: Path, fname: str, *, name: str, folded_into: str) -> None:
    """A page already in tombstone shape (issue athenaeum#716): ``status: folded``,
    ``folded_into``, and the ``embedded: false`` override every backend below
    must honor at index build / scan-on-query time."""
    (wiki / fname).write_text(
        "---\n"
        f"name: {name}\n"
        "status: folded\n"
        f"folded_into: {folded_into}\n"
        "embedded: false\n"
        "---\n\n"
        f"This content now lives on {folded_into}.\n"
    )


class TestTombstoneExcludedFromEveryIndex:
    """Each backend gets its OWN test — see module comment above."""

    def test_fts5_build_excludes_tombstone(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        _write_tombstone(
            wiki_with_pages, "folded-source.md", name="Folded Source", folded_into="acme-corp"
        )
        cache = _cache_beside(tmp_path)
        count = FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 3  # the 3 wiki_with_pages fixtures; tombstone excluded
        results = query_fts5_index("folded-source", cache)
        assert not results
        results = query_fts5_index("This content now lives on", cache)
        assert not results

    def test_vector_build_excludes_tombstone(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        pytest.importorskip("chromadb")
        _write_tombstone(
            wiki_with_pages, "folded-source.md", name="Folded Source", folded_into="acme-corp"
        )
        cache = _cache_beside(tmp_path)
        count = VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 3
        results = VectorBackend().query("folded source content lives", cache, n=5)
        assert "folded-source.md" not in [r[0] for r in results]

    def test_keyword_query_excludes_tombstone(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        _write_tombstone(
            wiki_with_pages, "folded-source.md", name="Folded Source", folded_into="acme-corp"
        )
        cache = _cache_beside(tmp_path)
        results = KeywordBackend().query(
            "folded source content lives", cache, wiki_store=_store_over(wiki_with_pages.parent)
        )
        assert "folded-source.md" not in [r[0] for r in results]


class TestKeywordCheapLocalScan:
    """Issue athenaeum#981 (S6): ``KeywordBackend`` gates its scan-on-query walk
    on the ``cheap_local_scan`` capability (design note §7 honest-refusal
    rule)."""

    def test_refuses_on_surface_without_cheap_local_scan(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        from tests.store_fakes import NoCheapScanStore

        backend = KeywordBackend()
        cache = _cache_beside(tmp_path)
        with pytest.raises(KeywordScanNotSupportedError, match="FTS5"):
            backend.query(
                "lean startup",
                cache,
                wiki_store=_store_over(wiki_with_pages.parent),
                store=NoCheapScanStore(),
            )

    def test_queries_normally_on_filesystem_store(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        backend = KeywordBackend()
        cache = _cache_beside(tmp_path)
        results = backend.query(
            "lean startup",
            cache,
            wiki_store=_store_over(wiki_with_pages.parent),
            store=FilesystemStore(wiki_with_pages, {}),
        )
        filenames = {fn for fn, _n, _s in results}
        assert "lean-startup.md" in filenames

    def test_default_store_is_filesystem_and_unaffected(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        """No ``store=`` passed (every pre-existing call site) still works —
        the zero-setup fallback is unchanged (AC3)."""
        backend = KeywordBackend()
        cache = _cache_beside(tmp_path)
        results = backend.query(
            "lean startup", cache, wiki_store=_store_over(wiki_with_pages.parent)
        )
        filenames = {fn for fn, _n, _s in results}
        assert "lean-startup.md" in filenames


class TestConvenienceFunctions:
    def test_build_fts5(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        count = build_fts5_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 3

    def test_query_fts5(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        build_fts5_index(_store_over(wiki_with_pages.parent), cache)
        results = query_fts5_index("acme", cache)
        assert len(results) > 0

    def test_accepts_str_paths(self, wiki_with_pages: Path, tmp_path: Path) -> None:
        cache = _cache_beside(tmp_path)
        count = build_fts5_index(_store_over(wiki_with_pages.parent), str(cache))
        assert count == 3
        results = query_fts5_index("acme", str(cache))
        assert len(results) > 0

    def test_explicit_fts5_query_string_caller_unchanged(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        """Issue athenaeum#1789 AC4: a caller that builds its OWN pre-quoted
        FTS5-shaped OR expression -- the same shape
        ``athenaeum.context.build_fts_query`` and the shell hook's own
        ``FTS_QUERY`` construction both produce (``'"term1" OR "term2"'``) --
        gets the same result set after this issue's body-indexing/bm25-
        weight/stopword changes as before them. ``FTS5Backend.query`` always
        re-tokenizes its ``query`` argument (never treats it as a literal
        MATCH expression -- see its docstring), so an explicit caller's
        already-quoted string round-trips through the exact same term
        extraction an ordinary natural-language query does; this pins that
        callers of this shape are not a special case this issue could have
        silently broken.
        """
        cache = _cache_beside(tmp_path)
        build_fts5_index(_store_over(wiki_with_pages.parent), cache)
        explicit_query = '"acme" OR "fintech"'
        results = query_fts5_index(explicit_query, cache)
        # Ordered results AND scores, not just membership: a caller of this
        # shape is depending on the exact ranking, and a membership-only
        # assertion would not have caught a reordering or a score drift
        # from this issue's bm25 weight/body-indexing changes.
        assert [r[0] for r in results] == ["acme-corp.md"]
        assert results[0][1] == "Acme Corp"
        # Score value tied to FTS5Backend._BM25_WEIGHTS's body component --
        # updated from -1.9025473882119777 when that weight moved 0.4 -> 0.15
        # (issue athenaeum#1789 rebase regression, PR athenaeum#1807; see
        # that constant's own comment in src/athenaeum/search.py).
        assert results[0][2] == pytest.approx(-1.8888951055308014, rel=1e-6)
        # Re-querying is deterministic -- the exact same explicit string
        # produces byte-identical ordered results and scores every time,
        # never a special-cased or non-reproducible path.
        assert query_fts5_index(explicit_query, cache) == results


class TestHybridRescueClasses:
    """Each backend rescues a failure class the other has.

    This is the evidence behind the README claim that the hybrid merge is
    load-bearing — not just "both backends work on the same wiki" but
    "neither backend alone surfaces the page on its rescue-class query."
    Without this pin, a future simplification that drops one backend will
    still pass ``test_query_finds_match`` on the obvious lexical queries
    and quietly regress the non-obvious ones.

    See ``docs/design/recall-architecture.md`` for the full walkthrough.
    """

    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    @pytest.fixture
    def rescue_wiki(self, tmp_path: Path) -> Path:
        """A two-entity wiki that exposes each backend's blind spot.

        - ``return-path.md``: short proper-noun entity (3 words of body). A
          vector query for "Return Path" embeds closer to pages containing
          the generic token "path" than to this sparse page. FTS5 phrase
          matching on the frontmatter finds it.
        - ``innovation-accounting.md``: a semantically-rich page that never
          uses the query tokens "iterative feedback loops." FTS5 can't
          match it; vector embeds the concepts together.
        """
        wiki = tmp_path / "wiki"
        wiki.mkdir()

        (wiki / "return-path.md").write_text(
            "---\n"
            "name: Return Path\n"
            "tags: [company, past-client]\n"
            "description: Email deliverability SaaS acquired by Validity\n"
            "---\n\n"
            "Brief stub.\n"
        )
        (wiki / "innovation-accounting.md").write_text(
            "---\n"
            "name: Innovation Accounting\n"
            "tags: [methodology, metrics]\n"
            "description: Ries's measurement framework for startups\n"
            "---\n\n"
            "A way to measure progress when traditional accounting fails. "
            "It emphasises learning milestones and validated experiments — "
            "the cycle of building a small change, measuring the result, "
            "and adjusting course based on what you learned. The core idea "
            "is that improvement compounds through short cycles of "
            "hypothesis, experiment, and adjustment rather than through "
            "one big plan.\n"
        )
        # A distractor page containing the token "path" so the vector query
        # for "Return Path" has a plausible-but-wrong nearest neighbour.
        (wiki / "migration-path.md").write_text(
            "---\n"
            "name: Migration Path\n"
            "tags: [infra]\n"
            "description: Generic upgrade path documentation\n"
            "---\n\n"
            "A migration path is the sequence of steps to move a system "
            "from one state to another.\n"
        )
        return wiki

    def test_fts5_rescues_short_proper_noun(
        self, rescue_wiki: Path, tmp_path: Path
    ) -> None:
        """FTS5 must find ``return-path.md`` on the query "Return Path"
        even though vector embedding places it below a "path"-heavy page.
        """
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(rescue_wiki.parent), cache)
        results = FTS5Backend().query("Return Path", cache, n=3)
        filenames = [r[0] for r in results]
        assert "return-path.md" in filenames, (
            "FTS5 must surface the proper-noun entity on a short query — "
            "this is the failure class vector embedding alone misses."
        )
        # And it must rank ahead of the distractor.
        assert (
            filenames.index("return-path.md") < filenames.index("migration-path.md")
            if "migration-path.md" in filenames
            else True
        )

    def test_vector_rescues_semantic_no_overlap(
        self, rescue_wiki: Path, tmp_path: Path
    ) -> None:
        """Vector must find ``innovation-accounting.md`` on a query that
        shares no literal tokens with its body or frontmatter.
        """
        cache = _cache_beside(tmp_path)
        VectorBackend().build_index(_store_over(rescue_wiki.parent), cache)
        results = VectorBackend().query("iterative feedback loops", cache, n=3)
        filenames = [r[0] for r in results]
        assert "innovation-accounting.md" in filenames, (
            "Vector must surface the semantic neighbour even when the "
            "query has zero lexical overlap — this is the failure class "
            "FTS5 alone misses."
        )

    def test_fts5_misses_semantic_query(
        self, rescue_wiki: Path, tmp_path: Path
    ) -> None:
        """FTS5 alone cannot find ``innovation-accounting.md`` on
        "iterative feedback loops." If this assertion ever flips (e.g.
        the page body gets rewritten to contain those words, or a
        porter-stemmer collision pulls it in), the rescue-class claim
        needs revisiting — not just the test.
        """
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(rescue_wiki.parent), cache)
        results = FTS5Backend().query("iterative feedback loops", cache, n=3)
        filenames = [r[0] for r in results]
        assert "innovation-accounting.md" not in filenames


class TestHybridRescueClassesExtraRoot:
    """Hybrid rescue semantics also hold when the winning doc lives in an
    extra intake root (``raw/auto-memory/<scope>/``) rather than wiki.

    The MCP recall layer feeds both wiki/ and extra-root docs through the
    same hybrid merge. If the rescue-class claim only held for wiki-rooted
    docs, a scope-indexed memory would silently fall out of recall on the
    exact failure-class queries that motivate the hybrid design. These
    tests pin the invariant: same rescue outcome regardless of which root
    the doc lives under.
    """

    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    @pytest.fixture
    def rescue_wiki_and_auto_memory(self, tmp_path: Path) -> tuple[Path, Path]:
        """Mirror of ``TestHybridRescueClasses.rescue_wiki`` but with the
        rescue targets relocated to ``raw/auto-memory/<scope>/``.

        - wiki holds only a ``path``-heavy distractor so the vector query
          for "Return Path" has a plausible-but-wrong nearest neighbour.
        - scope dir holds ``feedback_return_path.md`` (short proper-noun,
          FTS5 rescue class) and ``feedback_innovation_accounting.md``
          (semantic no-overlap, vector rescue class).
        """
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)

        # Distractor in wiki — token "path" so vector for "Return Path"
        # has a plausible-but-wrong nearest neighbour.
        (wiki / "migration-path.md").write_text(
            "---\n"
            "name: Migration Path\n"
            "tags: [infra]\n"
            "description: Generic upgrade path documentation\n"
            "---\n\n"
            "A migration path is the sequence of steps to move a system "
            "from one state to another.\n"
        )

        auto_memory = knowledge / "raw" / "auto-memory"
        scope = auto_memory / "-Users-tristankromer-Code"
        scope.mkdir(parents=True)

        # FTS5 rescue class — short proper-noun entity in extra root.
        (scope / "feedback_return_path.md").write_text(
            "---\n"
            "name: Return Path\n"
            "tags: [company, past-client]\n"
            "description: Email deliverability SaaS acquired by Validity\n"
            "---\n\n"
            "Brief stub.\n"
        )

        # Vector rescue class — semantically-rich page that never uses the
        # query tokens "iterative feedback loops."
        (scope / "feedback_innovation_accounting.md").write_text(
            "---\n"
            "name: Innovation Accounting\n"
            "tags: [methodology, metrics]\n"
            "description: Ries's measurement framework for startups\n"
            "---\n\n"
            "A way to measure progress when traditional accounting fails. "
            "It emphasises learning milestones and validated experiments — "
            "the cycle of building a small change, measuring the result, "
            "and adjusting course based on what you learned. The core idea "
            "is that improvement compounds through short cycles of "
            "hypothesis, experiment, and adjustment rather than through "
            "one big plan.\n"
        )
        return wiki, auto_memory

    def test_fts5_rescues_short_proper_noun_in_extra_root(
        self,
        rescue_wiki_and_auto_memory: tuple[Path, Path],
        tmp_path: Path,
    ) -> None:
        """FTS5 must surface ``feedback_return_path.md`` on "Return Path"
        even though the doc lives in ``raw/auto-memory/<scope>/`` rather
        than wiki/. Extra-root keys are ``<root_name>/<relpath>``.
        """
        wiki, auto_memory = rescue_wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki.parent), cache, indexed_roots=[auto_memory])
        results = FTS5Backend().query("Return Path", cache, n=3)
        filenames = [r[0] for r in results]
        expected = "auto-memory/-Users-tristankromer-Code/" "feedback_return_path.md"
        assert expected in filenames, (
            "FTS5 must surface the proper-noun entity on a short query "
            "when the doc lives in an extra intake root — same rescue "
            "class as wiki-rooted docs."
        )
        # And must rank ahead of the wiki distractor.
        if "migration-path.md" in filenames:
            assert filenames.index(expected) < filenames.index("migration-path.md")

    def test_vector_rescues_semantic_no_overlap_in_extra_root(
        self,
        rescue_wiki_and_auto_memory: tuple[Path, Path],
        tmp_path: Path,
    ) -> None:
        """Vector must surface ``feedback_innovation_accounting.md`` on a
        query with zero lexical overlap, even when the doc lives in
        ``raw/auto-memory/<scope>/`` rather than wiki/.
        """
        wiki, auto_memory = rescue_wiki_and_auto_memory
        cache = _cache_beside(tmp_path)
        VectorBackend().build_index(_store_over(wiki.parent), cache, indexed_roots=[auto_memory])
        results = VectorBackend().query("iterative feedback loops", cache, n=3)
        filenames = [r[0] for r in results]
        expected = (
            "auto-memory/-Users-tristankromer-Code/" "feedback_innovation_accounting.md"
        )
        assert expected in filenames, (
            "Vector must surface the semantic neighbour on a zero-overlap "
            "query when the doc lives in an extra intake root — same "
            "rescue class as wiki-rooted docs."
        )


# ---------------------------------------------------------------------------
# Incremental indexing (issue athenaeum#348) — whole-file hash diff for both backends
# ---------------------------------------------------------------------------


@pytest.fixture
def delta_spy(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Capture the ``(added, changed, removed)`` delta of the last rebuild.

    Both backends route the incremental delta through the module-level
    ``_compute_delta``; spying there is backend-agnostic. It is only invoked
    on the incremental path (a seeded manifest + live index), so the seed
    build leaves ``captured`` empty and the second build populates it.
    """
    captured: dict = {}
    orig = search_module._compute_delta

    def spy(current_hashes, stored_hashes):  # type: ignore[no-untyped-def]
        added, changed, removed = orig(current_hashes, stored_hashes)
        captured["added"] = added
        captured["changed"] = changed
        captured["removed"] = removed
        return added, changed, removed

    monkeypatch.setattr(search_module, "_compute_delta", spy)
    return captured


def _write_page(
    wiki: Path, fname: str, *, name: str, body: str, extra_fm: str = ""
) -> None:
    """Write a wiki page with the given frontmatter name/body."""
    fm = f"name: {name}\n"
    if extra_fm:
        fm += extra_fm if extra_fm.endswith("\n") else extra_fm + "\n"
    (wiki / fname).write_text(f"---\n{fm}---\n\n{body}\n")


class TestFTS5MetadataOnly:
    """Issue athenaeum#1789 (Quine follow-up): ``FTS5Backend.query``'s
    ``metadata_only`` parameter, in isolation from the wider
    develop-vs-head ranking question (see ``_VECTOR_XFAIL``'s comment in
    ``tests/evals/test_recall_covers_grep.py`` for that account).
    """

    @pytest.fixture
    def body_only_wiki(self, tmp_path: Path) -> Path:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "body-only.md").write_text(
            "---\n"
            "name: Sample Page Seven\n"
            "tags: [misc]\n"
            "aliases: [nothing relevant]\n"
            "description: Nothing about the query here\n"
            "---\n\n"
            "This body mentions zzzquokkabodyterm and elsewhereterm nowhere else.\n"
        )
        (wiki / "metadata-match.md").write_text(
            "---\n"
            "name: zzzquokkabodyterm Page\n"
            "tags: [misc]\n"
            "---\n\n"
            "Unrelated body content.\n"
        )
        return wiki

    def test_metadata_only_never_matches_body_only_term(
        self, body_only_wiki: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(body_only_wiki.parent), cache)
        # Sanity: with body indexed (default), the body-only term DOES
        # match -- proves the fixture actually exercises body indexing.
        default_results = FTS5Backend().query(
            "zzzquokkabodyterm", cache, n=10, wiki_store=_store_over(body_only_wiki.parent)
        )
        default_filenames = {r[0] for r in default_results}
        assert "body-only.md" in default_filenames

        # metadata_only=True must exclude the body-only page entirely --
        # only the page matching in NAME surfaces.
        meta_results = FTS5Backend().query(
            "zzzquokkabodyterm",
            cache,
            n=10,
            wiki_store=_store_over(body_only_wiki.parent),
            metadata_only=True,
        )
        meta_filenames = {r[0] for r in meta_results}
        assert "body-only.md" not in meta_filenames
        assert "metadata-match.md" in meta_filenames

    def test_unparenthesized_column_filter_mutation_leaks_body(
        self, body_only_wiki: Path, tmp_path: Path
    ) -> None:
        """Mutation-style regression test: proves the bug an unparenthesized
        FTS5 column filter has, the one ``metadata_only``'s own
        implementation avoids by wrapping its OR-expression in parens. If
        a future edit strips those parens, this test catches it directly
        against the SQL syntax rather than relying on an end-to-end ranking
        assertion to notice.
        """
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(body_only_wiki.parent), cache)
        db_path = cache / "wiki-index.db"

        # The bug: {cols}: "a" OR "b" binds the column filter to ONLY the
        # first term ("a"); "b" becomes an unrestricted, all-column
        # (body-included) match.
        buggy_query = (
            '{filename name tags aliases description}: '
            '"zzzquokkabodyterm" OR "elsewhereterm"'
        )
        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute(
                "SELECT filename FROM wiki WHERE wiki MATCH ?", (buggy_query,)
            ).fetchall()
        finally:
            conn.close()
        filenames = {r[0] for r in rows}
        assert "body-only.md" in filenames, (
            "this pins the BUG shape itself (unparenthesized filter leaks "
            "body matches) so a reader can see exactly what the parens in "
            "FTS5Backend.query's metadata_only implementation prevent"
        )

        # The fix: parenthesizing the OR-expression scopes BOTH terms.
        fixed_query = (
            '{filename name tags aliases description}: '
            '("zzzquokkabodyterm" OR "elsewhereterm")'
        )
        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute(
                "SELECT filename FROM wiki WHERE wiki MATCH ?", (fixed_query,)
            ).fetchall()
        finally:
            conn.close()
        filenames = {r[0] for r in rows}
        assert "body-only.md" not in filenames


class TestFTS5PersonRepoDisambiguation:
    """Issue athenaeum#1789 AC3: with ``body`` now indexed, an eponymous
    "named after" page (a repo's body naming the person it's named after)
    is exactly the shape that can leak into the person's own results if
    body content is weighted too close to name/aliases. Pins the
    ``person_not_repo``/``repo_not_person`` disambiguation win from
    ``tests/evals/data/corpus/core/04-identity-collision.yaml`` (measured
    live via ``tests/evals/test_recall_covers_grep.py``'s ``must_not_rank``
    reporting) as a standalone, offline unit test.
    """

    @pytest.fixture
    def person_repo_wiki(self, tmp_path: Path) -> Path:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "person-rowan-wrenfield.md").write_text(
            "---\n"
            'name: "Rowan Wrenfield"\n'
            "aliases:\n"
            '  - "Rowan"\n'
            '  - "R. Wrenfield"\n'
            "tags: [person, partner]\n"
            "---\n\n"
            "Rowan Wrenfield is a founding partner and chaired the 2026 "
            "pricing review. Rowan's decision on pricing was to hold the "
            "day rate flat through the financial year.\n"
        )
        (wiki / "repo-rowanwrenfield.md").write_text(
            "---\n"
            'name: "rowanwrenfield"\n'
            "aliases:\n"
            '  - "rowanwrenfield repo"\n'
            "tags: [repository, software]\n"
            "---\n\n"
            "rowanwrenfield is an internal code repository. It is named "
            "after Rowan Wrenfield, who wrote the first version, but the "
            "repository has no opinions, decisions, or pricing authority "
            "of its own. A question about what Rowan Wrenfield decided is "
            "a question about the PERSON, not about this repository. The "
            "repository has 4 maintainers.\n"
        )
        return wiki

    def test_person_query_ranks_person_above_eponymous_repo(
        self, person_repo_wiki: Path, tmp_path: Path
    ) -> None:
        """Only two pages exist in this fixture, so both inevitably match
        (a toy fixture has no distractor mass to push a loser out of a
        top-k window the way the live eval corpus does) -- the invariant a
        minimal fixture CAN pin is relative order: the person must rank
        strictly ahead of the repo that merely names her, matching the
        live corpus's actual mechanism (competing pages outrank the repo,
        not a hard exclusion).
        """
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(person_repo_wiki.parent), cache)
        results = FTS5Backend().query(
            "what did Rowan Wrenfield decide about pricing?", cache, n=5
        )
        filenames = [r[0] for r in results]
        assert filenames.index("person-rowan-wrenfield.md") < filenames.index(
            "repo-rowanwrenfield.md"
        ), (
            "the repo's own body naming its namesake must not outrank the "
            "person on a question about the person"
        )

    def test_repo_query_ranks_repo_above_namesake_person(
        self, person_repo_wiki: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(person_repo_wiki.parent), cache)
        results = FTS5Backend().query(
            "how many maintainers does the rowanwrenfield repository have?",
            cache,
            n=5,
        )
        filenames = [r[0] for r in results]
        assert "repo-rowanwrenfield.md" in filenames
        # The person page may not match this query's vocabulary at all
        # (it names none of "maintainers"/"rowanwrenfield"/"repository") --
        # the guard only needs to not always prefer the person, which a
        # missing-or-ranked-after person page both satisfy.
        if "person-rowan-wrenfield.md" in filenames:
            assert filenames.index("repo-rowanwrenfield.md") < filenames.index(
                "person-rowan-wrenfield.md"
            ), "the guard must not simply always prefer the person page"


class TestFTS5Incremental:
    """Hash-diff coverage for the FTS5 backend: add/update/delete/no-op."""

    @pytest.fixture
    def seeded(self, wiki_with_pages: Path, tmp_path: Path) -> tuple[Path, Path]:
        cache = _cache_beside(tmp_path)
        # Seed build writes the manifest; subsequent builds go incremental.
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert (cache / "fts5-manifest.json").is_file()
        return wiki_with_pages, cache

    def test_noop_touches_nothing(
        self,
        seeded: tuple[Path, Path],
        delta_spy: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        wiki, cache = seeded
        # Also spy the row-builder: on a no-op it must never be called.
        rows_built = {"n": 0}
        orig_row = FTS5Backend._row_for

        def counting_row(name, path, text, meta, **kwargs):  # type: ignore[no-untyped-def]
            rows_built["n"] += 1
            return orig_row(name, path, text, meta, **kwargs)

        monkeypatch.setattr(FTS5Backend, "_row_for", staticmethod(counting_row))

        count = FTS5Backend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["added"] == []
        assert delta_spy["changed"] == []
        assert delta_spy["removed"] == []
        assert rows_built["n"] == 0  # zero inserts on a no-op
        assert count == 3

    def test_add_new_page(self, seeded: tuple[Path, Path], delta_spy: dict) -> None:
        wiki, cache = seeded
        _write_page(
            wiki,
            "growth-loops.md",
            name="Growth Loops",
            body="Compounding acquisition loops for startups.",
        )
        count = FTS5Backend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["added"] == ["growth-loops.md"]
        assert delta_spy["changed"] == []
        assert delta_spy["removed"] == []
        assert count == 4
        results = FTS5Backend().query("growth loops compounding", cache)
        assert "growth-loops.md" in [r[0] for r in results]

    def test_update_body(self, seeded: tuple[Path, Path], delta_spy: dict) -> None:
        wiki, cache = seeded
        # Same frontmatter, different body → whole-file hash changes.
        (wiki / "acme-corp.md").write_text(
            "---\n"
            "name: Acme Corp\n"
            "tags: [client, fintech]\n"
            "description: Enterprise client in financial services\n"
            "---\n\n"
            "Acme Corp pivoted to a quantum cryptography product line.\n"
        )
        count = FTS5Backend().build_index(_store_over(wiki.parent), cache)
        # A whole-file hash change re-indexes even when the change is in the
        # body — the differ never MISSES the edit regardless of whether the
        # body itself is part of the query surface.
        assert delta_spy["changed"] == ["acme-corp.md"]
        assert delta_spy["added"] == []
        assert delta_spy["removed"] == []
        assert count == 3  # replace, not accrete
        # The page is still present and findable via its frontmatter.
        results = FTS5Backend().query("acme fintech", cache)
        assert "acme-corp.md" in [r[0] for r in results]
        # Issue athenaeum#1789: FTS5 now indexes ``body`` too (previously
        # frontmatter-only), so the edited body's own vocabulary is
        # searchable — the re-index actually changed the query surface.
        results = FTS5Backend().query("quantum cryptography", cache)
        assert "acme-corp.md" in [r[0] for r in results]

    def test_update_frontmatter_only(
        self, seeded: tuple[Path, Path], delta_spy: dict
    ) -> None:
        """A frontmatter-only edit (body byte-identical) must re-index.

        The whole-file hash covers frontmatter, so an audience/tag/name
        change is caught where a body-only hash would miss it (athenaeum#312).
        """
        wiki, cache = seeded
        # Body identical to the fixture; only the tags line changes.
        (wiki / "customer-development.md").write_text(
            "---\n"
            "name: Customer Development\n"
            "tags: [methodology, customers, sales]\n"
            "description: Steve Blank's customer development process\n"
            "---\n\n"
            "Customer development is a four-step framework for startups.\n"
        )
        count = FTS5Backend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["changed"] == ["customer-development.md"]
        assert delta_spy["added"] == []
        assert delta_spy["removed"] == []
        assert count == 3

    def test_delete_page(self, seeded: tuple[Path, Path], delta_spy: dict) -> None:
        wiki, cache = seeded
        (wiki / "acme-corp.md").unlink()
        count = FTS5Backend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["removed"] == ["acme-corp.md"]
        assert delta_spy["added"] == []
        assert delta_spy["changed"] == []
        assert count == 2
        # Deleted page must disappear from recall.
        results = FTS5Backend().query("acme fintech", cache)
        assert "acme-corp.md" not in [r[0] for r in results]

    def test_flip_inactive_is_a_delete(
        self, seeded: tuple[Path, Path], delta_spy: dict
    ) -> None:
        """A page that flips to inactive (deprecated) drops from the index."""
        wiki, cache = seeded
        (wiki / "acme-corp.md").write_text(
            "---\n"
            "name: Acme Corp\n"
            "tags: [client, fintech]\n"
            "description: Enterprise client in financial services\n"
            "deprecated: true\n"
            "---\n\n"
            "Acme Corp is a fintech company.\n"
        )
        count = FTS5Backend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["removed"] == ["acme-corp.md"]
        assert count == 2
        results = FTS5Backend().query("acme fintech", cache)
        assert "acme-corp.md" not in [r[0] for r in results]

    def test_flip_to_tombstone_is_a_delete(
        self, seeded: tuple[Path, Path], delta_spy: dict
    ) -> None:
        """A page folded (issue athenaeum#716) mid-corpus — ``embedded: false``
        appended on reindex — is purged from the FTS5 index exactly like the
        ``deprecated: true`` flip above, proving "excluded from every index"
        for a page that was ALREADY indexed, not just a fresh build."""
        wiki, cache = seeded
        (wiki / "acme-corp.md").write_text(
            "---\n"
            "name: Acme Corp\n"
            "tags: [client, fintech]\n"
            "description: Enterprise client in financial services\n"
            "status: folded\n"
            "folded_into: some-other-page\n"
            "embedded: false\n"
            "---\n\n"
            "Acme Corp is a fintech company.\n"
        )
        count = FTS5Backend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["removed"] == ["acme-corp.md"]
        assert count == 2
        results = FTS5Backend().query("acme fintech", cache)
        assert "acme-corp.md" not in [r[0] for r in results]

    def test_full_flag_rebuilds_from_scratch(self, seeded: tuple[Path, Path]) -> None:
        """``incremental=False`` wipes and rebuilds (seed / reindex --full)."""
        wiki, cache = seeded
        _write_page(
            wiki,
            "extra.md",
            name="Extra",
            body="An extra page body.",
        )
        count = FTS5Backend().build_index(_store_over(wiki.parent), cache, incremental=False)
        assert count == 4
        results = FTS5Backend().query("extra page body", cache)
        assert "extra.md" in [r[0] for r in results]


class TestVectorIncremental:
    """Hash-diff coverage for the vector backend: add/update/delete/no-op."""

    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    @pytest.fixture
    def seeded(self, wiki_with_pages: Path, tmp_path: Path) -> tuple[Path, Path]:
        cache = _cache_beside(tmp_path)
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert (cache / "vector-manifest.json").is_file()
        return wiki_with_pages, cache

    def test_noop_reembeds_nothing(
        self,
        seeded: tuple[Path, Path],
        delta_spy: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        wiki, cache = seeded
        # Spy the embed/add path: on a no-op it must never be called.
        added_records = {"n": 0}
        orig_add = VectorBackend._add_records

        def counting_add(self, collection, records, *args):  # type: ignore[no-untyped-def]
            added_records["n"] += len(records)
            return orig_add(self, collection, records, *args)

        monkeypatch.setattr(VectorBackend, "_add_records", counting_add)

        count = VectorBackend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["added"] == []
        assert delta_spy["changed"] == []
        assert delta_spy["removed"] == []
        assert added_records["n"] == 0  # zero re-embeds on a no-op
        assert count == 3

    def test_add_new_page(self, seeded: tuple[Path, Path], delta_spy: dict) -> None:
        wiki, cache = seeded
        _write_page(
            wiki,
            "growth-loops.md",
            name="Growth Loops",
            body="Compounding acquisition loops for startups.",
        )
        count = VectorBackend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["added"] == ["growth-loops.md"]
        assert delta_spy["removed"] == []
        assert count == 4
        results = VectorBackend().query("compounding acquisition loops", cache)
        assert "growth-loops.md" in [r[0] for r in results]

    def test_update_body(self, seeded: tuple[Path, Path], delta_spy: dict) -> None:
        wiki, cache = seeded
        (wiki / "acme-corp.md").write_text(
            "---\n"
            "name: Acme Corp\n"
            "tags: [client, fintech]\n"
            "description: Enterprise client in financial services\n"
            "---\n\n"
            "Acme Corp pivoted to a quantum cryptography product line.\n"
        )
        count = VectorBackend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["changed"] == ["acme-corp.md"]
        assert delta_spy["added"] == []
        assert delta_spy["removed"] == []
        assert count == 3  # replace, not accrete

    def test_update_frontmatter_only(
        self, seeded: tuple[Path, Path], delta_spy: dict
    ) -> None:
        wiki, cache = seeded
        # Body byte-identical; only frontmatter tags change.
        (wiki / "customer-development.md").write_text(
            "---\n"
            "name: Customer Development\n"
            "tags: [methodology, customers, sales]\n"
            "description: Steve Blank's customer development process\n"
            "---\n\n"
            "Customer development is a four-step framework for startups.\n"
        )
        count = VectorBackend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["changed"] == ["customer-development.md"]
        assert delta_spy["added"] == []
        assert delta_spy["removed"] == []
        assert count == 3

    def test_delete_page(self, seeded: tuple[Path, Path], delta_spy: dict) -> None:
        wiki, cache = seeded
        (wiki / "acme-corp.md").unlink()
        count = VectorBackend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["removed"] == ["acme-corp.md"]
        assert delta_spy["added"] == []
        assert delta_spy["changed"] == []
        assert count == 2
        results = VectorBackend().query("fintech financial services", cache, n=5)
        assert "acme-corp.md" not in [r[0] for r in results]

    def test_flip_inactive_is_a_delete(
        self, seeded: tuple[Path, Path], delta_spy: dict
    ) -> None:
        wiki, cache = seeded
        (wiki / "acme-corp.md").write_text(
            "---\n"
            "name: Acme Corp\n"
            "tags: [client, fintech]\n"
            "description: Enterprise client in financial services\n"
            "deprecated: true\n"
            "---\n\n"
            "Acme Corp is a fintech company.\n"
        )
        count = VectorBackend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["removed"] == ["acme-corp.md"]
        assert count == 2

    def test_flip_to_tombstone_is_a_delete_and_never_reembeds(
        self,
        seeded: tuple[Path, Path],
        delta_spy: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A page folded (issue athenaeum#716) mid-corpus — ``embedded: false``
        appended on reindex — proves BOTH halves of "never re-embedded": the
        reindex pass never calls the embed/add path for it (the spy below),
        AND its prior vector is purged (``removed`` + absent from query),
        exactly like ``test_flip_inactive_is_a_delete`` above proves for a
        ``deprecated`` flip."""
        wiki, cache = seeded
        added_records = {"n": 0}
        orig_add = VectorBackend._add_records

        def counting_add(self, collection, records, *args):  # type: ignore[no-untyped-def]
            added_records["n"] += len(records)
            return orig_add(self, collection, records, *args)

        monkeypatch.setattr(VectorBackend, "_add_records", counting_add)

        (wiki / "acme-corp.md").write_text(
            "---\n"
            "name: Acme Corp\n"
            "tags: [client, fintech]\n"
            "description: Enterprise client in financial services\n"
            "status: folded\n"
            "folded_into: some-other-page\n"
            "embedded: false\n"
            "---\n\n"
            "Acme Corp is a fintech company.\n"
        )
        count = VectorBackend().build_index(_store_over(wiki.parent), cache)
        assert delta_spy["removed"] == ["acme-corp.md"]
        assert count == 2
        assert added_records["n"] == 0  # never re-embedded
        results = VectorBackend().query("fintech financial services", cache, n=5)
        assert "acme-corp.md" not in [r[0] for r in results]

    def test_full_flag_rebuilds_from_scratch(self, seeded: tuple[Path, Path]) -> None:
        wiki, cache = seeded
        _write_page(
            wiki,
            "extra.md",
            name="Extra",
            body="An extra page body.",
        )
        count = VectorBackend().build_index(_store_over(wiki.parent), cache, incremental=False)
        assert count == 4

    def test_embedding_model_swap_forces_full_rebuild(
        self,
        seeded: tuple[Path, Path],
        delta_spy: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A different configured model must re-embed the whole corpus.

        The alternate EF is stubbed (no real model download) so the seam is
        exercised without a heavy embed. The manifest records the model, so
        a mismatch bypasses the incremental path entirely (no delta call).
        """
        wiki, cache = seeded

        # Stub the alternate embedding function so no model is downloaded.
        monkeypatch.setattr(VectorBackend, "_embedding_function", lambda self: None)
        backend = VectorBackend(embedding_model="some-other-model")
        count = backend.build_index(_store_over(wiki.parent), cache)
        # Model changed → full rebuild, so the delta spy was never invoked.
        assert "added" not in delta_spy
        assert count == 3
        # Manifest now records the swapped model.
        import json

        manifest = json.loads((cache / "vector-manifest.json").read_text())
        assert manifest["embedding_model"] == "some-other-model"


class TestIndexGlobs:
    """Corpus-scoping include/exclude globs (issue athenaeum#348 COULD)."""

    def test_exclude_glob_skips_matching_pages(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        count = FTS5Backend().build_index(
            _store_over(wiki_with_pages.parent), cache, exclude_globs=["acme-*.md"]
        )
        assert count == 2  # acme-corp.md excluded
        results = FTS5Backend().query("acme fintech", cache)
        assert "acme-corp.md" not in [r[0] for r in results]

    def test_include_glob_restricts_to_matching_pages(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        count = FTS5Backend().build_index(
            _store_over(wiki_with_pages.parent), cache, include_globs=["lean-*.md"]
        )
        assert count == 1  # only lean-startup.md
        results = FTS5Backend().query("lean startup methodology", cache)
        assert [r[0] for r in results] == ["lean-startup.md"]

    def test_default_indexes_everything(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        count = FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert count == 3  # no globs → index-all


class TestIncrementalHelpers:
    """Unit coverage for the shared hash-diff helpers."""

    def test_compute_delta(self) -> None:
        current = {"a.md": "h1", "b.md": "h2new", "c.md": "h3"}
        stored = {"a.md": "h1", "b.md": "h2old", "d.md": "h4"}
        added, changed, removed = search_module._compute_delta(current, stored)
        assert added == ["c.md"]
        assert changed == ["b.md"]
        assert removed == ["d.md"]

    def test_passes_globs_default(self) -> None:
        assert search_module._passes_globs("x.md", None, None) is True

    def test_passes_globs_include(self) -> None:
        assert search_module._passes_globs("lean.md", ["lean*"], None) is True
        assert search_module._passes_globs("acme.md", ["lean*"], None) is False

    def test_passes_globs_exclude(self) -> None:
        assert search_module._passes_globs("acme.md", None, ["acme*"]) is False
        assert search_module._passes_globs("lean.md", None, ["acme*"]) is True


class TestManifestStatsSchema:
    """Unit coverage for ``_manifest_stats``' opaque-token schema stamp
    (issue athenaeum#977) — direct coverage of the schema-mismatch and
    malformed-row branches that a full ``build_index`` round trip only
    reaches indirectly."""

    def test_none_manifest_returns_empty(self) -> None:
        assert search_module._manifest_stats(None) == {}

    def test_schema_mismatch_returns_empty(self) -> None:
        """A manifest whose top-level ``version`` isn't the current
        opaque-token schema (whether absent, v1, or the old v2 shape) has no
        usable prior stats — this is the "stamp mismatch forces one full
        re-hash" mechanism."""
        assert search_module._manifest_stats({"version": 1, "hashes": {}}) == {}
        assert (
            search_module._manifest_stats(
                {"version": 2, "hashes": {}, "stats": {"a.md": [0, 0, ""]}}
            )
            == {}
        )

    def test_current_schema_missing_stats_key_returns_empty(self) -> None:
        assert (
            search_module._manifest_stats(
                {"version": search_module._STORE_STATS_SCHEMA_VERSION, "hashes": {}}
            )
            == {}
        )

    def test_current_schema_malformed_row_is_skipped(self) -> None:
        """A row that's missing an element never crashes the build — it is
        just treated as having no usable prior stat for that one file."""
        manifest = {
            "version": search_module._STORE_STATS_SCHEMA_VERSION,
            "hashes": {},
            "stats": {"good.md": ["mtimehash:1", "2099-01-01"], "bad.md": ["only-one"]},
        }
        assert search_module._manifest_stats(manifest) == {
            "good.md": ("mtimehash:1", "2099-01-01")
        }


# ---------------------------------------------------------------------------
# Stat pre-filter (issue athenaeum#370) — skip re-reading files whose (mtime,size) match
# ---------------------------------------------------------------------------


class TestStatPreFilter:
    """The manifest stores per-file (mtime_ns, size); a stat match reuses the
    stored hash without reading/hashing the body (rsync-style heuristic)."""

    @pytest.fixture
    def hash_spy(self, monkeypatch: pytest.MonkeyPatch) -> dict:
        """Count sha256 invocations — one per file body actually read+hashed.

        The only ``hashlib.sha256`` caller on the FTS5 build path is the scan's
        read+hash of a file body, so the count is exactly the number of files
        NOT served by the stat fast-path.
        """
        calls = {"n": 0}
        orig = search_module.hashlib.sha256

        def spy(data: bytes = b"") -> object:
            calls["n"] += 1
            return orig(data)

        # Only this module's own ``hashlib``: storage hashes what it writes too.
        monkeypatch.setattr(search_module, "hashlib", types.SimpleNamespace(sha256=spy))
        return calls

    def test_seed_writes_v2_manifest_with_stats(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        """Issue athenaeum#977: the manifest's schema stamp is now 3 (the opaque
        store-adapter version token replaces the raw ``(mtime_ns, size)``
        pair — design note §6.2 D3)."""
        import json

        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        m = json.loads((cache / "fts5-manifest.json").read_text())
        assert m["version"] == search_module._STORE_STATS_SCHEMA_VERSION
        assert set(m["stats"]) == set(m["hashes"])
        # Each stat record is (version, valid_until) — version is FilesystemStore's
        # opaque "mtime_ns:size" token, compared for equality only (never parsed).
        rec = next(iter(m["stats"].values()))
        assert len(rec) == 2
        assert isinstance(rec[0], str) and ":" in rec[0]

    def test_unchanged_rebuild_reads_no_bodies(
        self, wiki_with_pages: Path, tmp_path: Path, hash_spy: dict, delta_spy: dict
    ) -> None:
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)  # seed reads+hashes
        hash_spy["n"] = 0  # reset AFTER the seed
        count = FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        # No file touched → every page stat-matches → zero bodies re-hashed.
        assert hash_spy["n"] == 0
        assert delta_spy["added"] == []
        assert delta_spy["changed"] == []
        assert delta_spy["removed"] == []
        assert count == 3

    def test_changed_file_is_rehashed_and_reindexed(
        self, wiki_with_pages: Path, tmp_path: Path, hash_spy: dict, delta_spy: dict
    ) -> None:
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        hash_spy["n"] = 0
        # Edit one body (size + mtime change) → only that file re-hashed.
        (wiki_with_pages / "acme-corp.md").write_text(
            "---\n"
            "name: Acme Corp\n"
            "tags: [client, fintech]\n"
            "description: Enterprise client in financial services\n"
            "---\n\n"
            "Acme Corp pivoted to a quantum cryptography product line entirely.\n"
        )
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert hash_spy["n"] == 1  # ONLY the changed file was read+hashed
        assert delta_spy["changed"] == ["acme-corp.md"]
        assert delta_spy["added"] == []
        assert delta_spy["removed"] == []

    def test_mtime_bump_same_content_touches_no_index_rows(
        self,
        wiki_with_pages: Path,
        tmp_path: Path,
        delta_spy: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A stat change with IDENTICAL content is re-hashed but never re-indexed.

        Bumping mtime breaks the (mtime,size) match, so the body is re-read to
        re-verify the hash — but the identical hash means the differ reports NO
        change and zero index rows are touched. This is the correctness backstop
        for the rsync heuristic: a stat change never causes a spurious re-index.
        """
        import os

        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        p = wiki_with_pages / "acme-corp.md"
        st = p.stat()
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))

        rows_built = {"n": 0}
        orig_row = FTS5Backend._row_for

        def counting_row(name, path, text, meta, **kwargs):  # type: ignore[no-untyped-def]
            rows_built["n"] += 1
            return orig_row(name, path, text, meta, **kwargs)

        monkeypatch.setattr(FTS5Backend, "_row_for", staticmethod(counting_row))
        count = FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert delta_spy["changed"] == []  # identical content → not a change
        assert rows_built["n"] == 0  # zero index rows touched
        assert count == 3

    def test_v1_manifest_backcompat_upgrades_to_v2(
        self, wiki_with_pages: Path, tmp_path: Path, hash_spy: dict
    ) -> None:
        """A v1 manifest (hashes only, no stats) loads, forces one full re-hash,
        and upgrades to the current opaque-token schema on write (athenaeum#977)."""
        import json

        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(
            _store_over(wiki_with_pages.parent), cache
        )  # writes the current schema
        mpath = cache / "fts5-manifest.json"
        m = json.loads(mpath.read_text())
        # Downgrade to a pre-athenaeum#370 v1 manifest: drop the stat map entirely.
        mpath.write_text(json.dumps({"version": 1, "hashes": m["hashes"]}))

        hash_spy["n"] = 0
        count = FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        # No stats → the fast-path can't fire → every file is read+hashed once.
        assert hash_spy["n"] == 3
        assert count == 3
        # The manifest is upgraded back to the current schema with a full stat map.
        m2 = json.loads(mpath.read_text())
        assert m2["version"] == search_module._STORE_STATS_SCHEMA_VERSION
        assert set(m2["stats"]) == set(m2["hashes"])

    def test_v2_manifest_backcompat_upgrades_to_current_schema(
        self, wiki_with_pages: Path, tmp_path: Path, hash_spy: dict
    ) -> None:
        """Issue athenaeum#977: the OLD v2 manifest shape (raw ``(mtime_ns, size,
        valid_until)`` stats, pre-opaque-token) is ALSO schema-incompatible —
        not just v1 — and forces exactly one full re-hash, same as v1."""
        import json

        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        mpath = cache / "fts5-manifest.json"
        m = json.loads(mpath.read_text())
        # Downgrade to the pre-athenaeum#977 v2 shape: (mtime_ns, size, valid_until).
        old_stats = {name: [0, 0, ""] for name in m["hashes"]}
        mpath.write_text(json.dumps({"version": 2, "hashes": m["hashes"], "stats": old_stats}))

        hash_spy["n"] = 0
        count = FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert hash_spy["n"] == 3  # forced full re-hash exactly once
        assert count == 3
        m2 = json.loads(mpath.read_text())
        assert m2["version"] == search_module._STORE_STATS_SCHEMA_VERSION
        assert set(m2["stats"]) == set(m2["hashes"])

    def test_valid_until_expiry_drops_page_without_reading(
        self, tmp_path: Path
    ) -> None:
        """A content-unchanged page whose valid_until has passed is dropped on a
        later build (date-expiry re-checked from the stored bound, no read)."""
        from datetime import date, timedelta

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # valid_until yesterday, but written "as of" a past build is simulated by
        # building first while still valid is not possible retroactively; instead
        # assert the stored-bound path: a page already expired is absent, and a
        # far-future page stays. Use a future bound so the seed indexes it.
        future = (date.today() + timedelta(days=3650)).isoformat()
        (wiki / "temp.md").write_text(
            f"---\nname: Temp\nvalid_until: {future}\n---\n\nStill valid.\n"
        )
        cache = _cache_beside(tmp_path)
        assert FTS5Backend().build_index(_store_over(wiki.parent), cache) == 1

        # Rewrite the manifest's stored valid_until to a PAST date, leaving stat
        # (mtime,size) untouched so the fast-path fires — the stored-bound expiry
        # re-check must then drop the page WITHOUT the file being read.
        import json

        mpath = cache / "fts5-manifest.json"
        m = json.loads(mpath.read_text())
        past = (date.today() - timedelta(days=1)).isoformat()
        name = next(iter(m["stats"]))
        version, _vu = m["stats"][name]
        m["stats"][name] = [version, past]
        mpath.write_text(json.dumps(m))

        # Guard: the body must NOT be read on this build (stat still matches).
        import athenaeum.search as sm

        orig = sm.hashlib

        def boom(_data: bytes = b"") -> object:  # pragma: no cover - guard
            raise AssertionError("stat-matched file must not be re-hashed")

        try:
            # Only this module's own ``hashlib``: storage hashes what it writes too.
            sm.hashlib = types.SimpleNamespace(sha256=boom)  # type: ignore[assignment]
            count = FTS5Backend().build_index(_store_over(wiki.parent), cache)
        finally:
            sm.hashlib = orig  # type: ignore[assignment]
        assert count == 0  # expired page dropped from the index


# ---------------------------------------------------------------------------
# Periodic full re-hash backstop (issue athenaeum#373) — heal the athenaeum#370 stat pre-filter's
# blind spot: a content edit that preserves BOTH (mtime_ns, size).
# ---------------------------------------------------------------------------


def _stat_preserving_edit(path: Path, old: str, new: str) -> None:
    """Replace ``old``->``new`` in ``path`` keeping (mtime_ns, size) identical.

    ``old`` and ``new`` MUST be equal length so the file size is unchanged; the
    original mtime is restored via ``os.utime``. This forges exactly the edit the
    athenaeum#370 stat fast-path cannot see — the manifest's stored ``(mtime_ns, size)``
    still match, so the stored hash would be wrongly reused without a re-hash.
    """
    import os

    assert len(old) == len(new), "edit must preserve byte length"
    st = path.stat()
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    assert path.stat().st_size == st.st_size  # size preserved
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))  # restore mtime
    assert path.stat().st_mtime_ns == st.st_mtime_ns


def _age_manifest_rehash(manifest_path: Path, days: float) -> None:
    """Rewind the manifest's ``last_full_rehash_at`` by ``days`` (issue athenaeum#373)."""
    import json
    import time

    m = json.loads(manifest_path.read_text())
    m["last_full_rehash_at"] = time.time() - days * 86400.0
    manifest_path.write_text(json.dumps(m))


@pytest.fixture
def hash_spy(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Count sha256 invocations — one per file body actually read+hashed."""
    calls = {"n": 0}
    orig = search_module.hashlib.sha256

    def spy(data: bytes = b"") -> object:
        calls["n"] += 1
        return orig(data)

    # Only this module's own ``hashlib``: storage hashes what it writes too.
    monkeypatch.setattr(search_module, "hashlib", types.SimpleNamespace(sha256=spy))
    return calls


class TestFullReHashBackstopFTS5:
    """athenaeum#373: a periodic full re-hash on the incremental path catches a
    stat-preserved content edit that athenaeum#370's fast-path would otherwise miss,
    without falling back to a full FTS5 rebuild."""

    def test_seed_stamps_last_full_rehash_at(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        import json
        import time

        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        m = json.loads((cache / "fts5-manifest.json").read_text())
        assert "last_full_rehash_at" in m
        assert abs(m["last_full_rehash_at"] - time.time()) < 60

    def test_fresh_uses_fast_path_and_preserves_timestamp(
        self, wiki_with_pages: Path, tmp_path: Path, hash_spy: dict, delta_spy: dict
    ) -> None:
        """A fresh manifest (recent stamp) + unchanged corpus keeps the stat
        fast-path (0 body reads) and does NOT bump last_full_rehash_at."""
        import json

        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        seed_stamp = json.loads((cache / "fts5-manifest.json").read_text())[
            "last_full_rehash_at"
        ]
        hash_spy["n"] = 0
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert hash_spy["n"] == 0  # fast-path: no body re-hashed
        assert delta_spy["changed"] == []
        # Timestamp preserved, not re-stamped on a non-stale build.
        after = json.loads((cache / "fts5-manifest.json").read_text())[
            "last_full_rehash_at"
        ]
        assert after == seed_stamp

    def test_stale_rehash_catches_stat_preserved_edit(
        self,
        wiki_with_pages: Path,
        tmp_path: Path,
        hash_spy: dict,
        delta_spy: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The key backstop test. An edit that preserves (mtime,size) is invisible
        to the fast-path; an aged manifest forces a re-hash that catches it, and
        only the ONE changed file is re-indexed (incremental delta, not a full
        rebuild)."""
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)

        # Forge a stat-preserved frontmatter edit (fintech -> medtech, both 7
        # chars). FTS5 indexes the tags, so a caught edit is searchable.
        p = wiki_with_pages / "acme-corp.md"
        _stat_preserving_edit(p, "fintech", "medtech")

        # Sanity: with the fresh manifest the fast-path WOULD miss it.
        pre = FTS5Backend().query("medtech", cache)
        assert "acme-corp.md" not in [r[0] for r in pre]

        # Age the manifest past the 7-day window and rebuild.
        _age_manifest_rehash(cache / "fts5-manifest.json", days=8)
        hash_spy["n"] = 0
        rows_built = {"n": 0}
        orig_row = FTS5Backend._row_for

        def counting_row(name, path, text, meta, **kwargs):  # type: ignore[no-untyped-def]
            rows_built["n"] += "view" not in kwargs  # not the row as it is shown
            return orig_row(name, path, text, meta, **kwargs)

        monkeypatch.setattr(FTS5Backend, "_row_for", staticmethod(counting_row))
        count = FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)

        # Stale forced a re-hash of EVERY file (3 bodies read+hashed)...
        assert hash_spy["n"] == 3
        # ...but only the one changed file entered the delta and was re-indexed
        # (a full rebuild would have re-inserted all 3 rows).
        assert delta_spy["changed"] == ["acme-corp.md"]
        assert delta_spy["added"] == []
        assert delta_spy["removed"] == []
        assert rows_built["n"] == 1
        assert count == 3
        # The edit is now caught and searchable.
        post = FTS5Backend().query("medtech", cache)
        assert "acme-corp.md" in [r[0] for r in post]

    def test_max_age_zero_always_rehashes(
        self, wiki_with_pages: Path, tmp_path: Path, hash_spy: dict
    ) -> None:
        """full_rehash_max_age_days=0 => never trust the fast-path."""
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        hash_spy["n"] = 0
        # Fresh manifest, unchanged corpus, but max_age 0 forces a full re-hash.
        FTS5Backend().build_index(
            _store_over(wiki_with_pages.parent), cache, full_rehash_max_age_days=0
        )
        assert hash_spy["n"] == 3

    def test_backcompat_no_timestamp_triggers_one_rehash_then_stamps(
        self, wiki_with_pages: Path, tmp_path: Path, hash_spy: dict
    ) -> None:
        """A manifest without last_full_rehash_at (pre-athenaeum#373) is infinitely stale:
        exactly one full re-hash, then it stamps and reverts to the fast-path."""
        import json

        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        mpath = cache / "fts5-manifest.json"
        m = json.loads(mpath.read_text())
        # Simulate a pre-athenaeum#373 manifest: keep stats, drop the timestamp.
        m.pop("last_full_rehash_at", None)
        mpath.write_text(json.dumps(m))

        hash_spy["n"] = 0
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert hash_spy["n"] == 3  # forced full re-hash exactly once
        m2 = json.loads(mpath.read_text())
        assert "last_full_rehash_at" in m2  # stamped

        # Next build is fresh again → fast-path, zero bodies read.
        hash_spy["n"] = 0
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert hash_spy["n"] == 0


class TestFullReHashBackstopVector:
    """athenaeum#373 for the vector backend: a stale re-hash catches a stat-preserved edit
    and re-embeds ONLY the changed file (no rmtree / full re-embed)."""

    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    def test_seed_stamps_last_full_rehash_at(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        import json
        import time

        cache = _cache_beside(tmp_path)
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        m = json.loads((cache / "vector-manifest.json").read_text())
        assert "last_full_rehash_at" in m
        assert abs(m["last_full_rehash_at"] - time.time()) < 60

    def test_fresh_uses_fast_path_and_preserves_timestamp(
        self, wiki_with_pages: Path, tmp_path: Path, hash_spy: dict, delta_spy: dict
    ) -> None:
        import json

        cache = _cache_beside(tmp_path)
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        seed_stamp = json.loads((cache / "vector-manifest.json").read_text())[
            "last_full_rehash_at"
        ]
        hash_spy["n"] = 0
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert hash_spy["n"] == 0
        assert delta_spy["changed"] == []
        after = json.loads((cache / "vector-manifest.json").read_text())[
            "last_full_rehash_at"
        ]
        assert after == seed_stamp

    def test_stale_rehash_catches_stat_preserved_edit(
        self,
        wiki_with_pages: Path,
        tmp_path: Path,
        hash_spy: dict,
        delta_spy: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cache = _cache_beside(tmp_path)
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)

        # Same-length body edit, mtime restored → invisible to the fast-path.
        p = wiki_with_pages / "acme-corp.md"
        _stat_preserving_edit(p, "fintech", "medtech")

        _age_manifest_rehash(cache / "vector-manifest.json", days=8)
        hash_spy["n"] = 0

        # Spy the embed/add path: a full re-embed would add all 3; the delta adds 1.
        added_records = {"n": 0}
        orig_add = VectorBackend._add_records

        def counting_add(self, collection, records, *args):  # type: ignore[no-untyped-def]
            added_records["n"] += len(records)
            return orig_add(self, collection, records, *args)

        monkeypatch.setattr(VectorBackend, "_add_records", counting_add)

        count = VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert hash_spy["n"] == 3  # stale forced a full re-hash
        assert delta_spy["changed"] == ["acme-corp.md"]
        assert delta_spy["added"] == []
        assert delta_spy["removed"] == []
        assert added_records["n"] == 1  # ONLY the changed file re-embedded
        assert count == 3

    def test_backcompat_no_timestamp_triggers_one_rehash_then_stamps(
        self, wiki_with_pages: Path, tmp_path: Path, hash_spy: dict
    ) -> None:
        import json

        cache = _cache_beside(tmp_path)
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        mpath = cache / "vector-manifest.json"
        m = json.loads(mpath.read_text())
        m.pop("last_full_rehash_at", None)
        mpath.write_text(json.dumps(m))

        hash_spy["n"] = 0
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert hash_spy["n"] == 3  # forced full re-hash exactly once
        assert "last_full_rehash_at" in json.loads(mpath.read_text())

        hash_spy["n"] = 0
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert hash_spy["n"] == 0  # fresh again → fast-path


class TestVectorExactSearchWidth:
    """Issue athenaeum#2023: the vector collection is created with an HNSW
    candidate width (``hnsw:search_ef``) wide enough that nearest-neighbour
    search is exact for a personal-sized corpus. chromadb's default (100)
    is approximate and build-order dependent -- measured dropping true
    top-15 neighbours in 5 of 5 fresh builds with the real embedder on the
    1000-page eval corpus -- and the setting only takes effect at
    ``create_collection`` time, so these pin (a) that a fresh build writes
    it and (b) that an index created before this change is rebuilt rather
    than reused incrementally with the old width.
    """

    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    @staticmethod
    def _persisted_search_ef(cache: Path) -> int | None:
        import chromadb
        from chromadb.api.client import SharedSystemClient

        from athenaeum.search import _VECTOR_COLLECTION, _VECTOR_DIR

        SharedSystemClient.clear_system_cache()
        client = chromadb.PersistentClient(path=str(cache / _VECTOR_DIR))
        col = client.get_collection(_VECTOR_COLLECTION, embedding_function=None)
        # The legacy ``hnsw:*`` metadata key is the one form every chromadb
        # release in our supported range persists; 1.x additionally mirrors
        # it into ``configuration_json`` -- checked when present so a release
        # that stopped honouring the legacy key would fail here, not in prod.
        value = (col.metadata or {}).get("hnsw:search_ef")
        config = getattr(col, "configuration_json", None)
        if value is not None and isinstance(config, dict) and isinstance(config.get("hnsw"), dict):
            assert config["hnsw"].get("ef_search") == value, (
                f"chromadb persisted hnsw:search_ef={value!r} as metadata but "
                f"ef_search={config['hnsw'].get('ef_search')!r} in its configuration"
            )
        return value

    def test_fresh_build_sets_exact_search_width(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert self._persisted_search_ef(cache) == VectorBackend._HNSW_SEARCH_EF
        # The width is a ceiling that must dominate any personal corpus the
        # hybrid pool queries over; a regression to chromadb's default would
        # reintroduce the approximate search this issue removed.
        assert VectorBackend._HNSW_SEARCH_EF >= 1000

    def test_index_built_under_old_width_is_fully_rebuilt(
        self, wiki_with_pages: Path, tmp_path: Path
    ) -> None:
        """A pre-athenaeum#2023 index: manifest stamped with the previous
        metadata schema version, collection created WITHOUT the width.
        The next (incremental-by-default) build must not reuse it."""
        import json
        import shutil

        import chromadb
        from chromadb.api.client import SharedSystemClient

        from athenaeum.search import _VECTOR_COLLECTION, _VECTOR_DIR, _VECTOR_MANIFEST

        cache = _cache_beside(tmp_path)
        VectorBackend().build_index(_store_over(wiki_with_pages.parent), cache)
        manifest_path = cache / _VECTOR_MANIFEST
        manifest = json.loads(manifest_path.read_text())
        manifest["metadata_schema_version"] = VectorBackend._METADATA_SCHEMA_VERSION - 1
        manifest_path.write_text(json.dumps(manifest))

        # Recreate the collection the way the previous release did: same
        # name, no hnsw:* metadata, chromadb's default width.
        vector_dir = cache / _VECTOR_DIR
        SharedSystemClient.clear_system_cache()
        shutil.rmtree(vector_dir)
        vector_dir.mkdir(parents=True)
        client = chromadb.PersistentClient(path=str(vector_dir))
        col = client.create_collection(_VECTOR_COLLECTION, embedding_function=None)
        col.add(ids=["stale.md"], embeddings=[[0.1, 0.2, 0.3]], documents=["stale"])
        assert self._persisted_search_ef(cache) is None

        assert VectorBackend().incremental_reuse_blocker(cache, manifest) is not None
        VectorBackend().build_index(
            _store_over(wiki_with_pages.parent), cache
        )  # incremental=True default

        assert self._persisted_search_ef(cache) == VectorBackend._HNSW_SEARCH_EF
        rebuilt = json.loads(manifest_path.read_text())
        assert rebuilt["metadata_schema_version"] == VectorBackend._METADATA_SCHEMA_VERSION
        assert "stale.md" not in rebuilt["hashes"]  # the old collection was wiped, not accreted


class TestFetchEmbeddingsNoModelLoad:
    """fetch_embeddings is a pure read; it must not attach the default (ONNX) EF."""

    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    def test_get_collection_called_with_no_embedding_function(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import chromadb
        from chromadb.api.client import Client, SharedSystemClient

        from athenaeum.search import _VECTOR_COLLECTION, _VECTOR_DIR

        cache = _cache_beside(tmp_path)
        vector_dir = cache / _VECTOR_DIR
        vector_dir.mkdir(parents=True)

        # Build a collection with PRE-COMPUTED embeddings and no EF, exactly as
        # the read path expects — so no ONNX model is needed to seed it either.
        SharedSystemClient.clear_system_cache()
        client = chromadb.PersistentClient(path=str(vector_dir))
        col = client.create_collection(_VECTOR_COLLECTION, embedding_function=None)
        col.add(
            ids=["a.md", "b.md"],
            embeddings=[[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]],
            documents=["x", "y"],
        )

        # Spy: fetch_embeddings must open the collection with embedding_function
        # explicitly None, so chromadb never constructs its default (ONNX) EF.
        captured: dict = {}
        orig_get = Client.get_collection

        def spy_get(self, name, *a, **k):  # type: ignore[no-untyped-def]
            captured["ef"] = k.get("embedding_function", "MISSING")
            return orig_get(self, name, *a, **k)

        monkeypatch.setattr(Client, "get_collection", spy_get)

        out = VectorBackend().fetch_embeddings(["a.md", "b.md"], cache)
        assert captured["ef"] is None
        assert set(out) == {"a.md", "b.md"}
        assert out["a.md"] == pytest.approx([0.1, 0.2, 0.3], abs=1e-6)


class TestEmbedTextsFallbackObservability:
    """Issue athenaeum#1032: the coarse embedding fallback used to engage silently
    three layers deep (``_get_ef`` init failure, ``embed_texts`` returning
    ``None``, and — one layer up — ``wiki_dedupe._resolve_wiki_embeddings``
    engaging the hashing-trick fallback, covered in test_wiki_dedupe.py).
    These tests force a failure deterministically via ``sys.modules`` /
    a stub raising EF — never real chromadb — so they pass regardless of
    whether the optional ``[vector]`` extra happens to be installed.
    """

    @pytest.fixture(autouse=True)
    def _reset_ef_memo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The ``_get_ef``/``embed_texts`` memo flags are process-global module
        state — reset them before every test in this class so one test's
        memoized failure can't mask another's warning assertion."""
        monkeypatch.setattr(embedding, "_EF", None)
        monkeypatch.setattr(embedding, "_EF_LOADED", False)
        monkeypatch.setattr(embedding, "_EMBED_TEXTS_NONE_WARNED", False)

    def test_the_model_is_built_once_and_held_to_few_threads(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#4190: chromadb's default function rebuilds it on every call."""
        minilm = pytest.importorskip("chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2")
        sessions: list[dict[str, Any]] = []
        instances: list[Any] = []

        class _Model:
            DOWNLOAD_PATH, EXTRACTED_FOLDER_NAME = "d", "e"
            ort = types.SimpleNamespace(
                SessionOptions=types.SimpleNamespace,
                GraphOptimizationLevel=types.SimpleNamespace(ORT_ENABLE_ALL=99),
                get_available_providers=lambda: [
                    "CoreMLExecutionProvider",
                    "CPUExecutionProvider",
                ],
                InferenceSession=lambda path, **kwargs: sessions.append(kwargs) or object(),
            )

            def __call__(self, texts: list[str]) -> list[list[float]]:
                instances.append(self)
                assert self.model
                return [[1.0] for _ in texts]

        monkeypatch.setattr(minilm, "ONNXMiniLM_L6_V2", _Model)
        embedder = embedding._get_ef()

        embedder(["one"])
        embedder(["two"])

        assert instances[0] is instances[1]
        (session,) = sessions
        assert session["sess_options"].intra_op_num_threads == 2
        assert session["providers"] == ["CPUExecutionProvider"]

        class _Replaced(_Model):
            pass

        monkeypatch.setattr(minilm, "ONNXMiniLM_L6_V2", _Replaced)
        embedder(["three"])
        assert isinstance(instances[2], _Replaced)

    def test_a_batch_is_padded_to_its_longest_text(self) -> None:
        """athenaeum#4190: chromadb pads every name to 256 tokens."""
        padded: list[int] = []

        class _Tokenizer:
            def no_padding(self) -> None:
                pass

            def encode_batch(self, texts: list[str]) -> list[Any]:
                return [types.SimpleNamespace(ids=t.split()) for t in texts]

            def enable_padding(self, *, length: int, **_kwargs: Any) -> None:
                padded.append(length)

        class _Model:
            tokenizer = _Tokenizer()

            def _download_model_if_not_exists(self) -> None:
                pass

        embedding._pad_to_longest(_Model(), ["a b", "c d e", "f"])

        assert padded == [3]

    def test_get_ef_warns_once_naming_exception_class_and_message(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A forced import failure logs exactly one WARNING naming the
        exception class and message; the pre-existing memoized-failure shape
        (``_EF`` stays ``None``, no repeated stack spam on a second call) is
        unchanged."""
        import logging
        import sys

        monkeypatch.setitem(sys.modules, "chromadb.utils", None)
        caplog.set_level(logging.WARNING, logger="athenaeum.embedding")

        first = embedding._get_ef()
        assert first is None
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "ModuleNotFoundError" in msg

        caplog.clear()
        second = embedding._get_ef()
        assert second is None
        assert not caplog.records  # memoized — no repeat warning on the second call

    def test_embed_texts_warns_once_when_no_ef_available(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``embed_texts`` returning ``None`` because no EF is available emits
        its own one-time WARNING (separate flag from ``_get_ef``'s) naming
        the fallback-hashing embedder as what will produce vectors instead."""
        import logging
        import sys

        monkeypatch.setitem(sys.modules, "chromadb.utils", None)
        caplog.set_level(logging.WARNING, logger="athenaeum.embedding")

        first = embedding.embed_texts(["hello"])
        assert first is None
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        fallback_hashing = [r for r in warnings if "fallback-hashing" in r.getMessage()]
        assert fallback_hashing, [r.getMessage() for r in warnings]

        caplog.clear()
        second = embedding.embed_texts(["hello"])
        assert second is None
        assert not caplog.records  # both _get_ef's and embed_texts' flags are one-time

    def test_embed_texts_warns_once_when_embedding_call_fails(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A different failure mode: ``_get_ef`` succeeds (a stub EF is
        memoized), but calling it raises. ``embed_texts`` still emits its own
        one-time WARNING naming the exception and the fallback embedder."""
        import logging

        class _BoomEF:
            def __call__(self, texts: list[str]) -> list[list[float]]:
                raise RuntimeError("boom: embedding call failed")

        monkeypatch.setattr(embedding, "_EF", _BoomEF())
        monkeypatch.setattr(embedding, "_EF_LOADED", True)
        caplog.set_level(logging.WARNING, logger="athenaeum.embedding")

        first = embedding.embed_texts(["hello"])
        assert first is None
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "RuntimeError" in msg
        assert "fallback-hashing" in msg

        caplog.clear()
        second = embedding.embed_texts(["hello"])
        assert second is None
        assert not caplog.records  # one-time — no repeat warning


def _auto_memory_page(name: str, topic_sentence: str, filler_claim: str) -> str:
    """Build a page shaped like a real auto-memory wiki page (athenaeum#1603).

    The frontmatter mirrors the real ``wiki/auto-*.md`` shape: a
    ``sources:`` provenance block carrying a verbose quoted ``claim:`` that
    has nothing to do with the page's own topic — this is what a cluster-
    fusion auto-memory page's frontmatter actually looks like, and it is
    long enough on its own (~1000+ chars) to exhaust the embedding model's
    effective context window before the body is ever reached. The body then
    carries the real, on-topic sentence — including the page's own title —
    that a title query should match.
    """
    return (
        "---\n"
        f"name: {name}\n"
        "type: auto-memory\n"
        "cluster_id: some-project-deadbeef0123\n"
        "cluster_centroid_score: 1.0\n"
        "contradictions_detected: false\n"
        "origin_scopes:\n"
        "- -some-project-scope\n"
        "sources:\n"
        "- session: 11111111-2222-3333-4444-555555555555\n"
        "  origin_scope: -some-project-scope\n"
        "  source_type: inferred\n"
        "  source_ref: 11111111-2222-3333-4444-555555555555\n"
        f"  claim: '{filler_claim}'\n"
        "---\n\n"
        f"{topic_sentence}\n"
    )


@pytest.mark.embedding
class TestExactTitleRanking:
    """athenaeum#1603 AC2/AC3/AC5: an exact-title query must rank its own page
    first, even when the page's frontmatter (routine for auto-memory pages
    with a ``sources:`` provenance block) is long enough to exhaust the
    embedding model's own context window before the body is reached.

    Cause (AC1), established by direct measurement (not inferred): for a
    real page whose frontmatter exceeds ~850 chars, embedding the
    frontmatter alone, the ``_DOC_LIMIT`` (4000-char) slice, and the whole
    file produced the SAME vector — cosine distance 1.5167 against the
    page's own title, all three ways. ``all-MiniLM-L6-v2``'s own max
    sequence length (~256 tokens ≈ 850 chars) truncates far below
    ``_DOC_LIMIT``, and ``_add_records`` fed it raw ``text`` — frontmatter
    first, body after — for every non-stub page, so that window was spent
    entirely on YAML/UUID boilerplate: the body never reached the model.
    The title (line 1) DID reach the model, just diluted into one line
    among ~250 tokens of noise. H1 (query/document embedded differently)
    and H4 (normalization mismatch) were ruled out separately: embedding
    identical short text through both the add and query code paths
    produced byte-identical, already-unit-norm vectors (distance 0.0). The
    fix strips frontmatter and leads with the title for every page (not
    only pointer stubs, and only when frontmatter parses — a page whose
    YAML fails to parse keeps the pre-fix behavior rather than guessing at
    a title), so the ~850 chars that actually reach the model are the ones
    an exact-title query can match.

    AC4: post-fix, the target page (0.9928) sits only 0.08 from the
    nearest unrelated distractor (0.9928 vs the real corpus's 1.0692) —
    too tight a margin for any relevance floor (athenaeum#1571) to separate
    on vector distance alone. FTS5 answered every phrasing of the real
    query with exactly one hit. Recommendation: treat FTS5 as the primary
    path for short, title/lexical-shaped queries, with vector search as
    the semantic complement — not as a below-floor fallback, since the
    floor cannot be set reliably at these distances.

    Deliberately marked ``embedding`` (deselected from the default suite,
    see ``pyproject.toml``): the bug is specifically about the REAL
    ``all-MiniLM-L6-v2`` model's ~256-token input window, which the
    default suite's offline lexical stand-in (``tests/offline_embeddings.py``,
    unbounded token hashing, no truncation) cannot reproduce — running
    this under the stub would pass regardless of the fix. Runs local/offline
    once the ONNX model is cached; no API key or metered spend involved.
    """

    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    _FILLER = (
        "On 2026-09-10 the operator set the next focus: evals for a "
        "completely unrelated workstream, because retrieval is downstream "
        "of compilation and cannot be fixed first. Operator stated belief: "
        "fields like related are written only by narrow routines, verified: "
        "sole writer is the split disposition in some other module, so the "
        "model judgement never gets to link, attach, consolidate or "
        "decompose. Live examples: one programme across several unlinked "
        "pages with no sub-pages spanning financials and people; several "
        "boards compiled as standalone pages instead of attached to the "
        "project or client page as source evidence. Graph: an epic with "
        "several children that land first, then a relatedness writer, a "
        "consolidation verdict, an intake-attachment eval, a decomposition "
        "eval, and a heuristic accuracy eval; retrieval siblings and a "
        "north-star run that several of them block. Decision on a prior "
        "issue (closed): delete a merge-worthiness gate outright rather than "
        "leave it default-off, since zero of many thousands of pairs were "
        "suppressed and a screening pass flips a double-digit percentage. "
        "Removal chore filed. Why: dead code that looks like a safety "
        "mechanism misleads; and evals must exist before any change so a "
        "fix is measurable, not anecdotal. How to apply: when asked to fix "
        "this area, route to the epic children and grade against the "
        "corpus; do not propose a change without an eval that fails today."
    )

    @pytest.fixture
    def wiki_with_auto_memory_pages(self, tmp_path: Path) -> Path:
        wiki = tmp_path / "wiki"
        wiki.mkdir()

        pages = {
            "auto-librarian-organisation-thesis.md": (
                "librarian-organisation-thesis",
                "The librarian organisation thesis argues that recall is "
                "downstream of how the wiki is compiled and organised.",
            ),
            "auto-goodreads-key-librarian.md": (
                "goodreads-key-librarian",
                "The goodreads key librarian workflow rotates the API key "
                "used to enrich book metadata for the print catalog.",
            ),
            "auto-librarian-scheduler.md": (
                "librarian-scheduler",
                "The librarian scheduler is the librarian component that "
                "schedules when the librarian's nightly compilation pass "
                "runs, relative to idle SessionEnd ticks.",
            ),
        }
        for filename, (title, sentence) in pages.items():
            (wiki / filename).write_text(
                _auto_memory_page(title, sentence, self._FILLER)
            )
        # A short, frontmatter-light distractor that mentions "librarian"
        # directly and plainly (like the real Davidson College library
        # workshop person-page from athenaeum#1603) — its whole body sits
        # comfortably inside the model's context window with nothing to
        # dilute it, so it is exactly the kind of page that wrongly
        # outranks a verbose auto-memory page pre-fix.
        (wiki / "molly-k.md").write_text(
            "---\nname: Molly K.\n---\n\n"
            "Molly K. is a person met at a Davidson College library "
            "workshop titled 'the librarian as opaque stage', where she "
            "discussed archival cataloguing of special collections.\n"
        )
        return wiki

    @pytest.mark.parametrize(
        ("query", "expected_filename"),
        [
            (
                "librarian organisation thesis",
                "auto-librarian-organisation-thesis.md",
            ),
            ("goodreads key librarian", "auto-goodreads-key-librarian.md"),
            ("librarian scheduler", "auto-librarian-scheduler.md"),
        ],
    )
    def test_exact_title_query_ranks_page_first(
        self,
        wiki_with_auto_memory_pages: Path,
        tmp_path: Path,
        query: str,
        expected_filename: str,
    ) -> None:
        cache = _cache_beside(tmp_path)
        backend = VectorBackend()
        backend.build_index(_store_over(wiki_with_auto_memory_pages.parent), cache)

        results = backend.query(query, cache, n=5)
        assert results, f"no results at all for {query!r}"
        top_filename = results[0][0]
        assert top_filename == expected_filename, (
            f"query {query!r} should rank its own page "
            f"({expected_filename!r}) first, got ranking "
            f"{[r[0] for r in results]} with distances "
            f"{[round(r[2], 4) for r in results]}"
        )


class TestExtractFrontmatterFieldsBlockList:
    """Regression guard for the block-list branch commit 324bb3c4 added to
    ``_extract_frontmatter_fields`` (``src/athenaeum/search.py:378-384``,
    issue athenaeum#1596 / athenaeum#1613).

    Before that commit the parser only understood inline ``tags: [a, b]`` /
    ``aliases: [a, b]`` — a YAML BLOCK list (``aliases:`` alone, then
    ``- item`` lines on their own, which is what ``render_frontmatter``
    actually emits for a Python list because it dumps with
    ``default_flow_style=False``) round-tripped to the empty string. These
    tests fail if the block branch is reverted: with it removed, every
    ``- item`` line here is silently dropped instead of being folded into
    ``tags``/``aliases``, so the assertions below on non-empty, itemized
    values go red.
    """

    def test_block_style_aliases_and_tags_are_parsed(self) -> None:
        # WikiEntity.render() -> render_frontmatter() is the REAL writer path
        # (the entity template shape) -- it dumps lists as YAML block style,
        # never inline [a, b], so this fixture is representative of what is
        # actually on disk, not a synthetic shape chosen to flatter the test.
        entity = WikiEntity(
            uid="30001",
            type="company",
            name="Acme Corp",
            aliases=["Nightjar", "NJC"],
            tags=["fintech", "client"],
        )
        text = entity.render()
        assert "\naliases:\n- Nightjar\n" in text, "fixture must really be block style"
        _name, tags, aliases, _description = _extract_frontmatter_fields(text)
        assert aliases == "Nightjar NJC"
        assert tags == "fintech client"

    def test_inline_style_aliases_and_tags_are_parsed(self) -> None:
        text = (
            "---\n"
            "name: Lean Startup\n"
            "tags: [methodology, startup]\n"
            "aliases: [lean, LSM]\n"
            "---\n\n"
            "Body.\n"
        )
        _name, tags, aliases, _description = _extract_frontmatter_fields(text)
        assert tags == "methodology, startup"
        assert aliases == "lean, LSM"

    def test_block_list_followed_by_another_key_does_not_leak(self) -> None:
        """A block list must stop consuming ``- item`` lines the moment a
        non-list key follows -- and a SECOND block key right after that must
        start its own fresh accumulation rather than inheriting the first."""
        text = (
            "---\n"
            "name: Sample\n"
            "aliases:\n"
            "  - Alt Name\n"
            "  - Nickname\n"
            "access: internal\n"
            "tags:\n"
            "  - active\n"
            "description: A page with a block list followed by another key.\n"
            "---\n\n"
            "Body.\n"
        )
        name, tags, aliases, description = _extract_frontmatter_fields(text)
        assert name == "Sample"
        assert aliases == "Alt Name Nickname"
        assert tags == "active"
        assert description == "A page with a block list followed by another key."


class TestBlockListIndexRegression:
    """Index-level guard (issue athenaeum#1613 AC2/AC3): the FTS5 build path
    must fill the ``aliases``/``tags`` columns from block-style frontmatter,
    and the FTS index must be able to find a page by an alias-only token.

    Fails against a parser that returns ``""`` for block lists: every count
    below would read 0 and the MATCH query would return no hits.
    """

    @pytest.fixture
    def block_style_wiki(self, tmp_path: Path) -> Path:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Three pages, only some of which carry aliases/tags, so the counts
        # below are a genuine partition rather than an artifact of every
        # fixture page matching.
        (wiki / "acme-corp.md").write_text(
            WikiEntity(
                uid="30001",
                type="company",
                name="Acme Corp",
                aliases=["Nightjar", "NJC"],
                tags=["fintech"],
                body="Acme Corp is a financial services company.\n",
            ).render()
        )
        (wiki / "widget-works.md").write_text(
            WikiEntity(
                uid="30002",
                type="company",
                name="Widget Works",
                tags=["manufacturing"],
                body="Widget Works makes widgets.\n",
            ).render()
        )
        (wiki / "plain-note.md").write_text(
            WikiEntity(
                uid="30003",
                type="concept",
                name="Plain Note",
                body="No aliases or tags on this one.\n",
            ).render()
        )
        return wiki

    def test_row_counts_match_the_fixtures_on_disk(
        self, block_style_wiki: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(block_style_wiki.parent), cache)
        conn = sqlite3.connect(str(cache / search_module._DB_NAME))
        try:
            aliases_count = conn.execute(
                "SELECT COUNT(*) FROM wiki WHERE aliases != ''"
            ).fetchone()[0]
            tags_count = conn.execute(
                "SELECT COUNT(*) FROM wiki WHERE tags != ''"
            ).fetchone()[0]
        finally:
            conn.close()
        # Only acme-corp.md carries aliases; acme-corp.md and
        # widget-works.md carry tags; plain-note.md carries neither.
        assert aliases_count == 1
        assert tags_count == 2

    def test_fts_match_on_alias_only_token_returns_the_page(
        self, block_style_wiki: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(block_style_wiki.parent), cache)
        # "Nightjar" appears ONLY in acme-corp.md's aliases -- not in any
        # page's name, body, tags, or description -- so a hit here proves
        # the aliases column is both filled AND indexed, not merely filled.
        results = FTS5Backend().query("Nightjar", cache)
        assert "acme-corp.md" in [r[0] for r in results]


class TestExtractFrontmatterFieldsNestedKeys:
    """Regression guard for athenaeum#1966: a NESTED key of the same name as
    one of the four recognized fields must never clobber the page's own
    top-level value. Covers both real-world shapes named in the issue — an
    indented mapping value under a sibling top-level key, and a second key
    inside a block-list entry.
    """

    def test_nested_mapping_key_does_not_clobber_top_level_name(self) -> None:
        text = (
            "---\n"
            "name: Real Page\n"
            "field_sources:\n"
            "  name: user:someone\n"
            "  tags: provenance-tag\n"
            "---\n\n"
            "Body.\n"
        )
        name, tags, _aliases, _description = _extract_frontmatter_fields(text)
        assert name == "Real Page"
        assert tags == ""

    def test_block_list_entry_second_key_does_not_clobber_top_level_name(
        self,
    ) -> None:
        text = (
            "---\n"
            "name: Real Page\n"
            "related:\n"
            "  - kind: x\n"
            "    name: something\n"
            "---\n\n"
            "Body.\n"
        )
        name, _tags, _aliases, _description = _extract_frontmatter_fields(text)
        assert name == "Real Page"

    def test_nested_aliases_and_description_do_not_clobber_top_level(self) -> None:
        text = (
            "---\n"
            "name: Real Page\n"
            "aliases:\n"
            "- Alt Name\n"
            "description: The real description.\n"
            "field_sources:\n"
            "  aliases: nested-alias\n"
            "  description: nested description that must not win\n"
            "---\n\n"
            "Body.\n"
        )
        name, _tags, aliases, description = _extract_frontmatter_fields(text)
        assert name == "Real Page"
        assert aliases == "Alt Name"
        assert description == "The real description."


class TestFTS5NestedFrontmatterKeyRegression:
    """Index-level guard (issue athenaeum#1966 AC2): the FTS5 build path must
    store the page's own top-level ``name``, not a colliding nested key, for
    a fixture page shaped like the two real-world collisions named in the
    issue.
    """

    @pytest.fixture
    def nested_key_wiki(self, tmp_path: Path) -> Path:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "real-page.md").write_text(
            "---\n"
            "name: Real Page\n"
            "field_sources:\n"
            "  name: user:someone\n"
            "related:\n"
            "  - kind: x\n"
            "    name: something\n"
            "---\n\n"
            "Body text about Real Page.\n"
        )
        return wiki

    def test_row_name_is_the_top_level_value_not_the_nested_one(
        self, nested_key_wiki: Path, tmp_path: Path
    ) -> None:
        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(nested_key_wiki.parent), cache)
        conn = sqlite3.connect(str(cache / search_module._DB_NAME))
        try:
            row = conn.execute(
                "SELECT name FROM wiki WHERE filename = ?", ("real-page.md",)
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row[0] == "Real Page"


class TestVectorAddRecordsNestedFrontmatterKeyRegression:
    """Vector-backend guard (issue athenaeum#1966 AC2): asserts
    ``VectorBackend._add_records``'s metadata construction directly against a
    fake collection object, rather than standing up a real embedder —
    chromadb is not installed in this container (``pytest.importorskip`` on
    ``chromadb`` skips every other ``TestVectorBackend`` test here for the
    same reason), and ``_add_records`` never imports or calls chromadb
    itself: it only calls ``collection.add(ids=, documents=, metadatas=)``,
    so a fake collection recording its call args exercises the real
    metadata-construction code path with no model load required.
    """

    class _FakeCollection:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def add(
            self,
            *,
            ids: list[str],
            documents: list[str],
            metadatas: list[dict[str, str]],
        ) -> None:
            self.calls.append(
                {"ids": ids, "documents": documents, "metadatas": metadatas}
            )

    def test_metadata_name_is_the_top_level_value_not_the_nested_one(self) -> None:
        text = (
            "---\n"
            "name: Real Page\n"
            "field_sources:\n"
            "  name: user:someone\n"
            "related:\n"
            "  - kind: x\n"
            "    name: something\n"
            "---\n\n"
            "Body text about Real Page.\n"
        )
        meta, _body = parse_frontmatter(text)
        record = (
            "real-page.md",
            Path("real-page.md"),
            "deadbeef",
            text,
            meta,
            ("0", "0"),
        )
        collection = self._FakeCollection()
        VectorBackend()._add_records(collection, [record])
        assert len(collection.calls) == 1
        assert collection.calls[0]["metadatas"][0]["name"] == "Real Page"


# ---------------------------------------------------------------------------
# reciprocal_rank_fusion / fts5_index_available (issue athenaeum#1792)
# ---------------------------------------------------------------------------


class TestReciprocalRankFusion:
    def test_surfaces_a_hit_present_in_only_one_list(self) -> None:
        """The exact failure mode athenaeum#1792 fixes: a page vector's own
        top-n misses entirely still surfaces via fusion because fts5 ranks
        it -- and vice versa."""
        from athenaeum.search import reciprocal_rank_fusion

        vector_only = [("a.md", "A", 0.5), ("b.md", "B", 0.9)]
        fts5_only = [("c.md", "C", -5.0), ("a.md", "A", -3.0)]
        fused = reciprocal_rank_fusion(vector_only, fts5_only, n=5)
        fused_files = [f for f, _n, _s in fused]
        assert "c.md" in fused_files
        assert "b.md" in fused_files

    def test_hit_in_both_lists_outranks_a_hit_in_only_one(self) -> None:
        from athenaeum.search import reciprocal_rank_fusion

        primary = [("both.md", "Both", 0.1), ("only-primary.md", "OnlyP", 0.2)]
        secondary = [("both.md", "Both", -1.0), ("only-secondary.md", "OnlyS", -2.0)]
        fused = reciprocal_rank_fusion(primary, secondary, n=5)
        assert fused[0][0] == "both.md"

    def test_truncates_to_n(self) -> None:
        from athenaeum.search import reciprocal_rank_fusion

        primary = [(f"{i}.md", str(i), float(i)) for i in range(10)]
        fused = reciprocal_rank_fusion(primary, [], n=3)
        assert len(fused) == 3

    def test_empty_secondary_preserves_primary_order(self) -> None:
        """No fts5 hits at all (e.g. the index was missing) degrades to
        exactly the primary list's own order, truncated to n -- the
        vector-only fallback path this function must support cleanly."""
        from athenaeum.search import reciprocal_rank_fusion

        primary = [("a.md", "A", 0.1), ("b.md", "B", 0.2), ("c.md", "C", 0.3)]
        fused = reciprocal_rank_fusion(primary, [], n=5)
        assert [f for f, _n, _s in fused] == ["a.md", "b.md", "c.md"]

    def test_k_parameter_is_the_standard_rrf_default(self) -> None:
        from athenaeum.search import _DEFAULT_RRF_K

        assert _DEFAULT_RRF_K == 60

    # -----------------------------------------------------------------
    # secondary_weight / guard_rank (issue athenaeum#1800 / athenaeum#1789
    # cross-lane regression). Both default to a no-op -- pinned here --
    # after a sweep against the four measured regressions found neither
    # lever fixes them without breaking far more than it fixes; see
    # ``athenaeum.recall_settings.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT`` /
    # ``RECALL_HYBRID_GUARD_RANK_DEFAULT``'s own comments and
    # ``_DEFAULT_HYBRID_K``'s comment in search.py for the swept
    # values. Kept as reviewable, working knobs for a different corpus
    # shape, not this issue's fix.
    # -----------------------------------------------------------------

    def test_default_secondary_weight_is_a_no_op(self) -> None:
        from athenaeum.search import reciprocal_rank_fusion

        primary = [("both.md", "Both", 0.1)]
        secondary = [("both.md", "Both", -1.0)]
        with_default = reciprocal_rank_fusion(primary, secondary, n=5)
        explicit_1_0 = reciprocal_rank_fusion(primary, secondary, n=5, secondary_weight=1.0)
        assert with_default == explicit_1_0

    def test_secondary_weight_below_one_reduces_secondary_only_score(self) -> None:
        from athenaeum.search import reciprocal_rank_fusion

        secondary_only = [("s.md", "S", -1.0)]
        full_weight = reciprocal_rank_fusion([], secondary_only, n=1)
        half_weight = reciprocal_rank_fusion([], secondary_only, n=1, secondary_weight=0.5)
        assert half_weight[0][2] == full_weight[0][2] / 2

    def test_secondary_weight_never_touches_primary_only_score(self) -> None:
        from athenaeum.search import reciprocal_rank_fusion

        primary_only = [("p.md", "P", 0.1)]
        full_weight = reciprocal_rank_fusion(primary_only, [], n=1)
        zero_weight = reciprocal_rank_fusion(primary_only, [], n=1, secondary_weight=0.0)
        assert full_weight == zero_weight

    def test_default_guard_rank_is_a_no_op(self) -> None:
        """guard_rank=0 (the default) must be byte-identical to guard_rank
        not existing -- proven against the exact scenario a nonzero guard
        changes: a strongly-ranked single-list hit vs. a moderately-ranked
        both-list hit."""
        from athenaeum.search import reciprocal_rank_fusion

        primary = [("single.md", "Single", 0.1), ("filler-a.md", "A", 0.2)]
        secondary = [
            ("both.md", "Both", -1.0),
            ("filler-b.md", "B", -2.0),
            ("filler-c.md", "C", -3.0),
        ]
        # "both.md" also needs to appear in primary at a moderate rank to
        # construct the crowding shape guard_rank is meant to catch.
        primary_with_both = [*primary, ("both.md", "Both", 0.3)]
        no_guard = reciprocal_rank_fusion(primary_with_both, secondary, n=5)
        explicit_zero = reciprocal_rank_fusion(primary_with_both, secondary, n=5, guard_rank=0)
        assert no_guard == explicit_zero

    def test_guard_rank_protects_a_strong_single_list_hit(self) -> None:
        """A single-list hit ranked at or better than guard_rank, within
        its own list, must outrank every both-list hit -- regardless of
        fused score -- once guarding is enabled."""
        from athenaeum.search import reciprocal_rank_fusion

        # "single.md": primary rank 1, absent from secondary.
        # "both.md": primary rank 2, secondary rank 1 -- a strong
        # BOTH-list hit that would normally outscore "single.md".
        primary = [("single.md", "Single", 0.1), ("both.md", "Both", 0.2)]
        secondary = [("both.md", "Both", -5.0)]

        unguarded = reciprocal_rank_fusion(primary, secondary, n=2)
        assert unguarded[0][0] == "both.md"  # both-list hit wins without a guard

        guarded = reciprocal_rank_fusion(primary, secondary, n=2, guard_rank=1)
        assert guarded[0][0] == "single.md"  # guard protects the single-list hit
        assert guarded[1][0] == "both.md"

    def test_guard_rank_does_not_protect_a_weakly_ranked_single_list_hit(self) -> None:
        from athenaeum.search import reciprocal_rank_fusion

        # "weak.md" is primary rank 2 -- worse than a guard_rank of 1, so
        # it must NOT be protected ahead of "both.md" (present in both
        # lists at rank 1 each, the strongest possible fused score).
        primary = [("both.md", "Both", 0.1), ("weak.md", "Weak", 0.2)]
        secondary = [("both.md", "Both", -5.0)]
        guarded = reciprocal_rank_fusion(primary, secondary, n=2, guard_rank=1)
        assert guarded[0][0] == "both.md"  # unprotected -- ordered by fused score


class TestFts5IndexAvailable:
    def test_false_when_no_db_file(self, tmp_path: Path) -> None:
        from athenaeum.search import fts5_index_available

        assert fts5_index_available(tmp_path) is False

    def test_true_after_fts5_build(self, tmp_path: Path, wiki_with_pages: Path) -> None:
        from athenaeum.search import fts5_index_available

        cache = _cache_beside(tmp_path)
        FTS5Backend().build_index(_store_over(wiki_with_pages.parent), cache)
        assert fts5_index_available(cache) is True


class TestStoreOpenedAboveTheWiki:
    """A store open at the root and a wiki at ``<root>/knowledge/wiki`` (athenaeum#3910)."""

    def test_build_and_query_keep_working(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, store: object
    ) -> None:
        wiki = tmp_path / "knowledge" / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "lean-startup.md").write_text(
            "---\nname: Lean Startup\ndescription: Build-measure-learn\n---\n\nLearning.\n"
        )
        cache = tmp_path_factory.mktemp("cache")
        assert FTS5Backend().build_index(_store_over(wiki.parent), cache) == 1
        assert [h[0] for h in FTS5Backend().query("lean", cache)] == ["lean-startup.md"]
        hits = KeywordBackend().query("lean", cache, wiki_store=_store_over(wiki.parent))
        assert [h[0] for h in hits] == ["lean-startup.md"]


# -- a build that looks at named files only is not a fresh index ---------------


def _indexed_store(tmp_path: Path) -> tuple[Path, Path, Path]:
    """``(knowledge, cache, a note's path)``: two pages, and a note not yet indexed."""
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    notes = knowledge / "raw" / "notes"
    notes.mkdir(parents=True)
    for name in ("first", "second"):
        (knowledge / "wiki" / f"{name}.md").write_text(
            f"---\nname: {name}\n---\n\nA page.\n", encoding="utf-8"
        )
    return knowledge, tmp_path / "cache", notes / "new.md"


def _build(backend: Any, knowledge: Path, cache: Path, only: list[Path] | None = None) -> None:
    from athenaeum.storage import facade_for

    backend.build_index(
        facade_for(knowledge),
        cache,
        indexed_roots=[knowledge / "raw" / "notes"],
        full_rehash_max_age_days=float("inf"),
        only_files=only,
    )


def _later_pages(knowledge: Path, note: Path) -> None:
    """Somebody else writes a page, and then this writer its note."""
    (knowledge / "wiki" / "elsewhere.md").write_text(
        "---\nname: elsewhere\n---\n\nNot seen by a one-file build.\n", encoding="utf-8"
    )
    note.write_text("A note.\n", encoding="utf-8")


class _FakeCollection:
    def __init__(self) -> None:
        self.ids: set[str] = set()

    def add(self, ids: list[str], **_kwargs: Any) -> None:
        self.ids.update(ids)

    def get(self, ids: list[str], **_kwargs: Any) -> dict[str, list[str]]:
        return {"ids": [i for i in ids if i in self.ids]}

    def delete(self, ids: list[str]) -> None:
        self.ids.difference_update(ids)

    def count(self) -> int:
        return len(self.ids)


@pytest.fixture
def fake_chromadb(monkeypatch: pytest.MonkeyPatch) -> _FakeCollection:
    """A stand-in for chromadb: one collection that keeps the ids given to it."""
    import types

    collection = _FakeCollection()
    client = types.SimpleNamespace(
        create_collection=lambda *_a, **_k: collection,
        get_collection=lambda *_a, **_k: collection,
    )
    chromadb = types.ModuleType("chromadb")
    def persistent(path: str, **_kwargs: Any) -> Any:
        os.makedirs(path, exist_ok=True)
        Path(path, "chroma.sqlite3").touch()  # what says a collection is there
        return client

    chromadb.PersistentClient = persistent  # type: ignore[attr-defined]
    client_module = types.ModuleType("chromadb.api.client")
    client_module.SharedSystemClient = types.SimpleNamespace(  # type: ignore[attr-defined]
        clear_system_cache=lambda: None
    )
    for name, module in (
        ("chromadb", chromadb),
        ("chromadb.api", types.ModuleType("chromadb.api")),
        ("chromadb.api.client", client_module),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(VectorBackend, "_get_chromadb", lambda _self: chromadb)
    monkeypatch.setattr(VectorBackend, "_embedding_function", lambda _self: None)
    return collection


def test_a_one_file_vector_build_is_not_a_fresh_index(
    tmp_path: Path, fake_chromadb: _FakeCollection
) -> None:
    from athenaeum.hook_status import unresolved_vector_failures, vector_built_at
    from athenaeum.search import _record_vector_failure, vector_refresh_needed

    knowledge, cache, note = _indexed_store(tmp_path)
    _build(VectorBackend(), knowledge, cache)
    built = vector_built_at(cache)
    assert built is not None
    _record_vector_failure(cache, "vector_refresh_failed", RuntimeError("boom"))
    time.sleep(1.1)  # the freshness rule compares whole seconds
    _later_pages(knowledge, note)

    _build(VectorBackend(), knowledge, cache, only=[note])

    assert "notes/new.md" in fake_chromadb.ids
    assert "elsewhere.md" not in fake_chromadb.ids
    assert vector_built_at(cache) == built
    assert [r["event"] for r in unresolved_vector_failures(cache)] == ["vector_refresh_failed"]
    assert vector_refresh_needed(cache, note.stat().st_mtime)

    _build(VectorBackend(), knowledge, cache)  # the control: a build that lists

    assert "elsewhere.md" in fake_chromadb.ids
    assert unresolved_vector_failures(cache) == []
    assert vector_built_at(cache) > built


def test_a_one_file_fts5_build_keeps_the_index_file_time(tmp_path: Path) -> None:
    knowledge, cache, note = _indexed_store(tmp_path)
    _build(FTS5Backend(), knowledge, cache)
    index = cache / "wiki-index.db"
    os.utime(index, (1_000_000, 1_000_000))
    _later_pages(knowledge, note)

    _build(FTS5Backend(), knowledge, cache, only=[note])
    assert int(index.stat().st_mtime) == 1_000_000

    _build(FTS5Backend(), knowledge, cache)
    assert int(index.stat().st_mtime) > 1_000_000


def test_a_one_file_build_lists_when_a_page_has_no_recorded_time(tmp_path: Path) -> None:
    """Taken for complete, that manifest would drop the page from the index."""
    knowledge, cache, note = _indexed_store(tmp_path)
    _build(FTS5Backend(), knowledge, cache)
    manifest = cache / "fts5-manifest.json"
    record = json.loads(manifest.read_text(encoding="utf-8"))
    del record["stats"]["second.md"]
    manifest.write_text(json.dumps(record), encoding="utf-8")
    note.write_text("A note.\n", encoding="utf-8")

    _build(FTS5Backend(), knowledge, cache, only=[note])

    with sqlite3.connect(cache / "wiki-index.db") as conn:
        names = {row[0] for row in conn.execute("SELECT filename FROM wiki")}
    assert names == {"first.md", "second.md", "notes/new.md"}


def test_a_file_time_that_cannot_be_put_back_loses_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage import local

    knowledge, cache, note = _indexed_store(tmp_path)
    _build(FTS5Backend(), knowledge, cache)
    note.write_text("A note.\n", encoding="utf-8")

    def refused(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(local, "set_mtime", refused)
    _build(FTS5Backend(), knowledge, cache, only=[note])

    manifest = json.loads((cache / "fts5-manifest.json").read_text(encoding="utf-8"))
    assert "notes/new.md" in manifest["hashes"]


def test_a_pointer_is_embedded_as_one_fixed_text(
    tmp_path: Path, fake_chromadb: _FakeCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#4510: the id would move the vector, and with it the order of a search.

    An index from before is put right by embedding the pages with a pointer again, and no
    others: one without pointers embeds nothing.
    """
    import hashlib

    from athenaeum.storage.markers import pointer_text, withheld_marker

    embedded: dict[str, str] = {}
    add = fake_chromadb.add

    def recorded(ids: list[str], documents: list[str], **rest: Any) -> None:
        embedded.update(zip(ids, documents, strict=True))
        add(ids, **rest)

    monkeypatch.setattr(fake_chromadb, "add", recorded)
    knowledge, cache = tmp_path / "k", tmp_path / "cache"
    wiki = knowledge / "wiki"
    wiki.mkdir(parents=True)
    (knowledge / "raw" / "notes").mkdir(parents=True)
    ids = ("0123456789abcdef" * 2, "fedcba9876543210" * 2)
    for name, record in zip(("one", "two"), ids, strict=True):
        pointer = pointer_text("contact-details", record)
        (wiki / f"{name}.md").write_text(
            f"---\nname: Ada {pointer}\n---\n\nReach {pointer}, or {pointer}.\n", encoding="utf-8"
        )
    (wiki / "plain.md").write_text("---\nname: plain\n---\n\nNothing withheld.\n", encoding="utf-8")
    backend = VectorBackend()
    _build(backend, knowledge, cache)
    marker = withheld_marker("contact-details")
    assert embedded["one.md"] == embedded["two.md"]
    assert embedded["one.md"].count(marker) == 3
    assert not any(record in text for text in embedded.values() for record in ids)

    def from_an_older_version() -> None:
        manifest = cache / "vector-manifest.json"
        found = json.loads(manifest.read_text(encoding="utf-8"))
        found["version"] = 4
        found["hashes"] = {
            name: hashlib.sha256((wiki / name).read_bytes()).hexdigest() for name in found["hashes"]
        }
        manifest.write_text(json.dumps(found), encoding="utf-8")
        assert backend.incremental_reuse_blocker(cache, found) is None  # no full rebuild
        embedded.clear()

    from_an_older_version()
    _build(backend, knowledge, cache)
    assert sorted(embedded) == ["one.md", "two.md"]
    embedded.clear()
    _build(backend, knowledge, cache)
    assert embedded == {}

    for name in ("one", "two"):
        (wiki / f"{name}.md").unlink()
    _build(backend, knowledge, cache)
    from_an_older_version()
    _build(backend, knowledge, cache)
    assert embedded == {}
