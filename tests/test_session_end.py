# SPDX-License-Identifier: Apache-2.0
"""Tests for `athenaeum session-end` — the change-gated SessionEnd path (athenaeum#350).

`session_end` composes the incremental `ingest` engine (athenaeum#349) with the
incremental `reindex` (athenaeum#348) as ONE change-gated command: the cwc SessionEnd
hook and the nightly-after-librarian path both invoke it so a memory
`remember`ed by one agent becomes recallable by every other agent after that
session ends — closing the ~24h gap where a raw fact sat uncompiled until the
next nightly librarian run.

Two guarantees under test:

* Composition + cost bound: new raw → ingest + reindex; an idle SessionEnd
  (nothing new) is a fast no-op with zero LLM work AND no reindex; a failed
  compile never indexes a half-built wiki; `--full` forces both steps.
* End-to-end cross-agent recall (the issue's acceptance criterion): session A
  `remember`s a fact, session A's SessionEnd runs `session_end`, and session B
  `recall`s the fully-compiled wiki entry — no waiting for the nightly run.

All LLM/embedder work is stubbed. The `tier0_passthrough` structured path
exercises the "compiles with NO LLM cost" guarantee: the mocked Anthropic
client's `messages.create` is asserted never-called.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum.cli import EXIT_LOCK_HELD, main

# Issue athenaeum#896: reuse the deadline suite's FakeClock + writing-`process_one`
# harness verbatim (same convention `test_librarian_heartbeat.py` follows) for
# the derived-inner-deadline graceful-stop test below, rather than inventing a
# new one. Aliased to avoid colliding with this file's own tier0-oriented
# `_seed_knowledge_root` (no wiki/_schema — process_one is stubbed, so schema
# validity is irrelevant here, exactly as in the deadline suite).
from tests.test_librarian_deadline import (
    _FakeClock,
    _last_subject,
    _porcelain,
    _writing_process_one_factory,
)
from tests.test_librarian_deadline import (
    _seed_knowledge_root as _entity_seed_knowledge_root,
)

# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _seed_knowledge_root(tmp_path: Path) -> Path:
    """A minimal knowledge/ tree with .git, wiki/_schema, raw/sessions."""
    root = tmp_path / "knowledge"
    (root / "wiki" / "_schema").mkdir(parents=True)
    (root / "wiki" / "_schema" / "types.md").write_text(
        "# Types\n\n| Type |\n|------|\n| person |\n"
    )
    (root / "wiki" / "_schema" / "tags.md").write_text(
        "# Tags\n\n| Tag |\n|-----|\n| active |\n"
    )
    (root / "wiki" / "_schema" / "access-levels.md").write_text(
        "# Access\n\n| Level |\n|-------|\n| internal |\n"
    )
    sessions = root / "raw" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / ".gitkeep").write_text("")

    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _write_tier0_raw(
    root: Path,
    uid: str,
    name: str,
    ts: str,
    uuid8: str,
    *,
    session_dir: str = "sessions",
    origin_session: str | None = None,
) -> Path:
    """A pre-structured (tier0-eligible) raw intake file — uid/type/name set."""
    origin = f"originSessionId: {origin_session}\n" if origin_session else ""
    path = root / "raw" / session_dir / f"{ts}-{uuid8}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        f"uid: {uid}\n"
        "type: person\n"
        f"name: {name}\n"
        "tags: [active]\n"
        "access: internal\n"
        f"{origin}"
        "---\n\n"
        f"Notes about {name}.\n"
    )
    return path


def _assert_deferred_then_rebuilt(
    result: object, root: Path, cache: Path, backend: str
) -> None:
    """athenaeum#3320: a session end that found a full rebuild owed skipped it
    and left the marker; ``reindex`` (the rebuild's owner) then runs it and
    clears the marker."""
    from athenaeum import index_rebuild_marker
    from athenaeum.librarian import reindex

    assert result.reindexed is False  # type: ignore[attr-defined]
    assert result.full_rebuild_deferred  # type: ignore[attr-defined]
    marker = index_rebuild_marker.read_marker(cache)
    assert marker is not None and marker.deferrals == 1
    reindex(knowledge_root=root, wiki_root=root / "wiki", cache_dir=cache, backend=backend)
    assert index_rebuild_marker.read_marker(cache) is None


@pytest.fixture
def mock_anthropic(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Patch anthropic.Anthropic + a fake key so run()'s startup gate passes.

    Returns the mock client so tests can assert ``messages.create`` was never
    called (the tier0 "no LLM cost" guarantee).
    """
    import anthropic as anthropic_mod

    client = MagicMock()
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    return client


# ---------------------------------------------------------------------------
# session_end composition (librarian.session_end)
# ---------------------------------------------------------------------------


class TestSessionEndComposition:
    def test_new_raw_ingests_then_reindexes_no_llm(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            incremental=True,
            cache_dir=cache,
            backend="fts5",
        )

        assert result.exit_code == 0
        assert result.ingest.noop is False
        assert result.ingest.compiled == 1
        # Compile ran → reindex ran, and the new wiki page is in the index.
        assert result.reindexed is True
        assert result.reindex_pages >= 1
        assert result.backend == "fts5"
        # tier0 passthrough must never touch the model.
        mock_anthropic.messages.create.assert_not_called()
        # wiki page written; ingest stamp + index manifests created.
        assert list((root / "wiki").glob("p-0001-*.md"))
        assert (cache / "ingest-manifest.json").is_file()

    def test_vector_backend_without_chromadb_degrades_to_fts5_and_succeeds(
        self, tmp_path: Path, mock_anthropic: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#2592: a fresh install that followed the README quick
        start (``pip install athenaeum[mcp]`` only) gets ``search_backend:
        vector`` from ``athenaeum init`` -- and that config's own comment
        ("a default install without [chromadb] degrades to fts5 at query
        time with one logged warning, no traceback", mirrored in
        ``config.py``'s ``_DEFAULTS["search_backend"]`` docstring) promises a
        degrade, not a failure. Before this fix, ``session_end`` raised
        ``ImportError`` straight out of ``librarian.reindex`` the moment the
        compile-gated reindex ran under ``backend="vector"`` with chromadb
        absent -- surfacing to the CLI wrapper as a hard
        ``{"error": "ImportError: ...", "exit_code": 1}``, and (just as
        importantly) never building even the FTS5 index the query-time
        fallback needs something to answer from.

        Simulate chromadb's absence through ``VectorBackend._get_chromadb``
        -- the one choke point every backend method goes through for its
        chromadb handle -- rather than uninstalling the real chromadb this
        environment has.
        """
        from athenaeum.librarian import session_end
        from athenaeum.search import VectorBackend

        def _no_chromadb(self: VectorBackend) -> object:
            raise ImportError("No module named 'chromadb'")

        monkeypatch.setattr(VectorBackend, "_get_chromadb", _no_chromadb)

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            incremental=True,
            cache_dir=cache,
            backend="vector",
        )

        assert result.exit_code == 0, "must degrade, never error, per the yaml promise"
        assert result.reindexed is True
        assert result.reindex_pages >= 1
        # The backend actually used is reported, not the one requested -- a
        # caller inspecting the summary must see what really got built.
        assert result.backend == "fts5"
        # And the fts5 index genuinely exists on disk for a later query to
        # read -- not just a reported count.
        assert (cache / "wiki-index.db").is_file()
        assert (cache / "fts5-manifest.json").is_file()

    def test_idle_session_end_is_noop_and_skips_reindex(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert first.reindexed is True and first.ingest.compiled == 1

        # Nothing new since the last SessionEnd → ingest no-op → NO reindex.
        second = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert second.ingest.noop is True
        assert second.reindexed is False
        assert second.reindex_pages == 0
        assert second.exit_code == 0

    def test_failed_compile_skips_reindex_and_stamp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.librarian as lib

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        monkeypatch.setattr(lib, "run", lambda *a, **k: 1)  # simulate failure
        # Spy the reindex so we can assert it is never called on a bad compile.
        reindex_calls: list[bool] = []
        real_reindex = lib.reindex
        monkeypatch.setattr(
            lib,
            "reindex",
            lambda *a, **k: (reindex_calls.append(True), real_reindex(*a, **k))[1],
        )

        result = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert result.exit_code == 1
        assert result.reindexed is False
        assert reindex_calls == []
        # No stamp written on failure → next SessionEnd retries.
        assert not (cache / "ingest-manifest.json").exists()

    def test_dry_run_skips_reindex_and_stamp(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
            dry_run=True,
        )
        assert result.reindexed is False
        # Dry-run never stamps and never consumes the raw file.
        assert not (cache / "ingest-manifest.json").exists()
        assert list((root / "raw" / "sessions").glob("2024*.md"))

    def test_dry_run_previews_without_compile_cluster_or_model(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A dry-run is a pure manifest-diff preview (athenaeum#370): NO compile, NO
        clustering, NO chromadb/ONNX — yet it still reports the deltas."""
        import athenaeum.librarian as lib

        def _boom(*_a: object, **_k: object) -> object:
            raise AssertionError("must not run on a dry-run")

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        # The heavy compile pipeline (run → cluster → chromadb) must never fire.
        monkeypatch.setattr(lib, "run", _boom)
        monkeypatch.setattr(lib, "cluster_auto_memory_files", _boom)

        result = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
            dry_run=True,
        )
        assert result.dry_run is True
        assert result.reindexed is False
        # The preview still counts the new raw file...
        assert result.ingest.new_or_changed == 1
        assert result.ingest.noop is False
        # ...and reports a cheap wiki-diff reindex preview (no chromadb opened).
        assert result.reindex_would_change is not None
        assert result.reindex_would_change >= 0
        # No compile side effects: no wiki page, no stamp, raw preserved.
        assert not list((root / "wiki").glob("p-0001-*.md"))
        assert not (cache / "ingest-manifest.json").exists()
        assert list((root / "raw" / "sessions").glob("2024*.md"))
        # The JSON summary surfaces the preview count.
        summary = result.summary()
        assert summary["reindex_would_change"] == result.reindex_would_change

    def test_vector_backend_dry_run_never_opens_chromadb_or_onnx(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The PRODUCTION path: ``backend="vector"`` dry-run must stay a pure
        manifest-diff preview — it must NOT construct a chromadb client OR build
        any embedding function (the ONNX model). This pins the athenaeum#370 claim on the
        configured backend, not just fts5.
        """
        pytest.importorskip("chromadb")
        import chromadb

        import athenaeum.librarian as lib
        from athenaeum.search import VectorBackend

        root = _seed_knowledge_root(tmp_path)
        # A real wiki page so the would_change preview has something to diff.
        (root / "wiki" / "lean.md").write_text("---\nname: Lean\n---\n\nbody\n")
        _write_tier0_raw(root, "p-0001", "Alice", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        # Any attempt to open chromadb or build the embedding function on the
        # dry-run path fails the test immediately.
        def _no_chromadb(*_a: object, **_k: object) -> object:
            raise AssertionError(
                "chromadb.PersistentClient must not be opened on a dry-run"
            )

        def _no_ef(*_a: object, **_k: object) -> object:
            raise AssertionError("embedding function must not be built on a dry-run")

        monkeypatch.setattr(chromadb, "PersistentClient", _no_chromadb)
        monkeypatch.setattr(VectorBackend, "_embedding_function", _no_ef)
        # onnxruntime is optional; guard its session construction too when present.
        try:
            import onnxruntime as _ort

            monkeypatch.setattr(_ort, "InferenceSession", _no_ef)
        except ImportError:
            pass

        result = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
            dry_run=True,
        )
        # Completed without touching chromadb/ONNX (else the guards would raise).
        assert result.dry_run is True
        assert result.reindexed is False
        assert result.backend == "vector"
        assert result.ingest.new_or_changed == 1
        # Cheap wiki-diff preview: an int (would_change) or the null-with-note
        # fallback — either way, no chromadb was opened to compute it.
        summary = result.summary()
        assert "reindex_would_change" in summary
        if result.reindex_would_change is None:
            assert "reindex_would_change_note" in summary
        else:
            assert result.reindex_would_change >= 1  # the lean.md page
        # No compile/index side effects.
        assert not (cache / "ingest-manifest.json").exists()
        assert not (cache / "wiki-vectors").exists()

    def test_full_forces_recompile_and_full_reindex(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.librarian as lib

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"
        # Pre-seed an ingest stamp so an incremental run WOULD no-op.
        cache.mkdir()
        (cache / "ingest-manifest.json").write_text(
            json.dumps({"version": 1, "hashes": {}})
        )

        run_calls: list[bool] = []
        reindex_modes: list[bool] = []
        monkeypatch.setattr(lib, "run", lambda *a, **k: (run_calls.append(True), 0)[1])
        monkeypatch.setattr(
            lib,
            "reindex",
            lambda *a, **k: (
                reindex_modes.append(bool(k.get("incremental", True))),
                ("fts5", 0),
            )[1],
        )

        result = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            incremental=False,
            cache_dir=cache,
            backend="fts5",
        )
        assert result.ingest.mode == "full"
        assert run_calls == [True]  # --full ignored the stamp and compiled.
        assert result.reindexed is True
        assert reindex_modes == [False]  # full compile → full reindex.


# ---------------------------------------------------------------------------
# reindex gate keyed on index staleness, not compile activity (athenaeum#1456)
# ---------------------------------------------------------------------------


class TestReindexGateOnStaleness:
    @pytest.fixture(autouse=True)
    def _as_the_installs_hook(self):  # type: ignore[no-untyped-def]
        # The session-end hook is the install itself, which may read every location
        # (the index build reads through the store, athenaeum#3486).
        from athenaeum.request_context import Caller, acting_as

        with acting_as(Caller.system("hook")):
            yield

    """The reindex gate must consult the INDEX, not the ingest stamp (athenaeum#1456).

    Ingest and the index keep separate manifests. A raw file ingest has already
    recorded is ``new_or_changed: 0`` forever after, so gating the reindex on
    compile activity alone meant a page that missed its indexing window was
    never reconsidered — every later tick was also ``noop`` and also skipped,
    and the index drifted below the corpus and stayed there silently.

    Both halves matter. The positive case is the bug; the negative case is the
    guard against the overcorrection that turns every tick into a rebuild.
    """

    def test_noop_ingest_with_stale_index_still_reindexes(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """A page in the corpus that never reached the index IS picked up by a
        later tick, even though ingest reports ``noop``."""
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert first.reindexed is True

        # A wiki page that the index has never seen, with NO new raw behind it —
        # the production shape of a page that missed its indexing window.
        (root / "wiki" / "lean.md").write_text("---\nname: Lean\n---\n\nbody\n")

        second = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert second.exit_code == 0
        assert second.ingest.noop is True  # nothing new to compile...
        assert second.reindexed is True  # ...but the index was behind.
        assert second.reindex_pages >= 1
        # The staleness count is surfaced in the JSON summary so rebuild.log
        # shows WHY an otherwise-idle tick reindexed.
        assert second.reindex_would_change == 1
        assert second.summary()["reindex_would_change"] == 1

        # And the page is now actually retrievable — a third tick is idle again.
        third = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert third.ingest.noop is True and third.reindexed is False

    def test_noop_ingest_with_current_index_does_not_reindex(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The guard against the overcorrection: a current index must NOT be
        rebuilt on every tick just because the gate now checks staleness."""
        import athenaeum.librarian as lib

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert first.reindexed is True

        # Spy AFTER the legitimate first reindex: the second tick must not call it.
        reindex_calls: list[bool] = []
        real_reindex = lib.reindex
        monkeypatch.setattr(
            lib,
            "reindex",
            lambda *a, **k: (reindex_calls.append(True), real_reindex(*a, **k))[1],
        )

        second = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert second.ingest.noop is True
        assert reindex_calls == []  # asserted directly, not inferred.
        assert second.reindexed is False
        assert second.reindex_pages == 0
        assert second.reindex_would_change == 0

    def test_vector_backend_idle_tick_stays_cheap(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The PRODUCTION backend: the staleness check reads the vector manifest
        (a different path from fts5's) and must agree with what ``reindex``
        wrote — otherwise every tick rebuilds. Pinned by forbidding chromadb and
        the embedding model on the idle tick, which is also the athenaeum#370
        cheapness claim carried onto the non-dry-run path.
        """
        pytest.importorskip("chromadb")
        import chromadb

        import athenaeum.librarian as lib
        from athenaeum.search import VectorBackend

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert first.reindexed is True and first.backend == "vector"

        def _boom(*_a: object, **_k: object) -> object:
            raise AssertionError("idle tick must not open chromadb / build a model")

        monkeypatch.setattr(chromadb, "PersistentClient", _boom)
        monkeypatch.setattr(VectorBackend, "_embedding_function", _boom)

        second = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        # Nothing stale → no reindex, and the guards above never fired.
        assert second.ingest.noop is True
        assert second.reindexed is False
        assert second.reindex_would_change == 0

    def test_vector_backend_without_chromadb_idle_tick_also_stays_cheap(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Issue athenaeum#2592 (Seer review follow-up): on a chromadb-free
        install, the FIRST ``session_end`` tick degrades ``vector`` to
        ``fts5`` and writes an **fts5** manifest (the fix pinned in
        ``TestSessionEndComposition``). ``_reindex_would_change`` used to
        keep resolving the manifest from the CONFIGURED backend
        (``resolve_search_backend`` → still ``"vector"``) regardless of
        what the prior reindex actually wrote -- so on every later idle
        tick it diffed against a ``vector`` manifest that will never exist
        on this install shape, always reported the whole corpus as
        pending, and ``session_end`` redid a full reindex on EVERY call
        instead of taking the athenaeum#1456 idle fast path. Not a crash
        (no test caught it) -- a silent, permanent performance regression
        on exactly the install shape this issue is about.

        Measured directly (not inferred) against the real CLI before this
        fix: three consecutive ``session-end`` calls against an unchanged
        corpus all reported ``"reindexed": true`` and
        ``"reindex_would_change": 1``, never the idle fast path.

        Simulates chromadb's absence twice, matching the two call sites
        that each independently decide "is chromadb available":
        ``VectorBackend._get_chromadb`` (the real build's seam, used by the
        first tick's actual fallback reindex) and
        ``importlib.util.find_spec`` (the preview's own cheap check, which
        must never actually import chromadb per its own docstring
        invariant) scoped to the ``"chromadb"`` name only, so other
        ``find_spec`` callers in the same process are unaffected.
        """
        import importlib.util as _importlib_util

        import athenaeum.librarian as lib
        from athenaeum.search import VectorBackend

        def _no_chromadb(self: VectorBackend) -> object:
            raise ImportError("No module named 'chromadb'")

        monkeypatch.setattr(VectorBackend, "_get_chromadb", _no_chromadb)

        real_find_spec = _importlib_util.find_spec

        def _find_spec_no_chromadb(name: str, *a: object, **k: object) -> object:
            if name == "chromadb":
                return None
            return real_find_spec(name, *a, **k)

        monkeypatch.setattr(_importlib_util, "find_spec", _find_spec_no_chromadb)

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert first.reindexed is True
        assert first.backend == "fts5"  # degraded, per the athenaeum#2592 fix
        assert (cache / "fts5-manifest.json").is_file()
        assert not (cache / "vector-manifest.json").exists()

        reindex_calls: list[bool] = []
        real_reindex = lib.reindex
        monkeypatch.setattr(
            lib,
            "reindex",
            lambda *a, **k: (reindex_calls.append(True), real_reindex(*a, **k))[1],
        )

        second = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        # The fixed behaviour: nothing changed → the idle fast path, not
        # another full reindex. Before the fix this was `reindexed is True`
        # and `reindex_would_change == 1`, every single call.
        assert second.ingest.noop is True
        assert reindex_calls == [], "idle tick must not call reindex() at all"
        assert second.reindexed is False
        assert second.reindex_pages == 0
        assert second.reindex_would_change == 0

        # And it stays idle on a THIRD tick too -- not a one-time settle.
        third = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert third.ingest.noop is True
        assert third.reindexed is False
        assert third.reindex_would_change == 0

    def test_unembedded_class_does_not_wedge_the_gate_open(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """Scan parity: the staleness preview must apply the SAME filters as the
        build, or the gate never closes.

        ``config`` gates the athenaeum#532 ``is_embedded`` filter inside
        ``_scan_indexed_records``. The build threads it and therefore writes a
        manifest WITHOUT pages whose class routes to an ``embedded: false``
        surface. If the preview omits it, those pages are counted as ``added``
        against a manifest that will never contain them — a delta that cannot
        converge, so every idle tick reindexes forever. On the vector backend
        that is a chromadb open plus an embedding-model load per tick.

        The other two negative tests run against a corpus with zero filtered
        pages, so they pin the gate arithmetic but cannot catch parity drift.
        This one can: it asserts the count CONVERGES across consecutive idle
        ticks, not merely that it is zero once.
        """
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        # A surface INSIDE wiki/ (so both scans still walk the page) that is
        # nonetheless not embedded — the shape that makes the two scans differ.
        (root / "athenaeum.yaml").write_text(
            "storage:\n"
            "  adapters:\n"
            "    notes-unembedded:\n"
            "      backing_store: markdown\n"
            "      surface_root: wiki\n"
            "      corpus_policy:\n"
            "        embedded: false\n"
            "        recallable: false\n"
            "        merge_eligible: false\n"
            # athenaeum#3170: a whole-page rule rather than storage.mapping, so
            # the off-corpus location is declared (the same placement).
            "  routes:\n"
            "    - page_type: note\n"
            "      to: [notes-unembedded]\n"
        )
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert first.reindexed is True

        # A page the BUILD will refuse to index (unembedded class) but which
        # sits in the scanned tree all the same.
        (root / "wiki" / "scratch-note.md").write_text(
            "---\nname: Scratch\ntype: note\n---\n\nbody\n"
        )

        # Two consecutive idle ticks. The first may legitimately reindex (the
        # page is new to the scan); the second must NOT — by then the build has
        # had its chance and the delta has to have converged to zero.
        session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        third = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )

        assert third.ingest.noop is True
        assert third.reindex_would_change == 0, (
            "staleness preview disagrees with the build about which pages count "
            "— the gate is wedged open and every idle tick will reindex"
        )
        assert third.reindexed is False

    # -- athenaeum#1459: the preview must apply the BUILD's invalidation checks --
    #
    # A manifest hash-diff is a strict SUBSET of what ``build_index`` treats as
    # invalidating. Each test below breaks the index in a way the corpus scan
    # cannot see — the manifest still matches the wiki byte for byte — and
    # asserts the next idle tick notices anyway. Since athenaeum#3320 the
    # tick does not run the full rebuild itself: it leaves the marker, and the
    # rebuild's owner (``reindex``) runs it and clears the marker. Each then
    # asserts a THIRD tick is idle again: a blocker that never clears would be
    # an infinite rebuild loop, which is the athenaeum#1458 failure in the
    # opposite direction.

    def test_deleted_index_under_an_intact_manifest_is_rebuilt(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """Row 1, probe-confirmed on athenaeum#1458: delete the index file and
        leave the manifest, and the hash-diff reports 0 forever — so nothing
        ever rebuilt the index that recall was querying.

        The build has always refused to reuse an index whose DB is gone; only
        the preview did not know that.
        """
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert first.reindexed is True

        db = cache / "wiki-index.db"
        manifest = cache / "fts5-manifest.json"
        assert db.is_file() and manifest.is_file()
        db.unlink()  # the manifest stays: the corpus scan still matches it.

        second = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert second.ingest.noop is True  # nothing new to compile...
        # ...and the index was gone. athenaeum#3320: session end notices, but
        # leaves the full rebuild to its owner instead of running it.
        _assert_deferred_then_rebuilt(second, root, cache, "fts5")
        assert db.is_file()

        third = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert third.reindex_would_change == 0 and third.reindexed is False

    def test_non_vector_backend_name_previews_the_index_reindex_builds(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """``backend="keyword"`` must consult the FTS5 blocker, because that is
        what :func:`reindex` actually builds under any non-``vector`` name.

        ``reindex`` is ``if backend_name == "vector": build_vector_index(...)
        else: build_fts5_index(...)`` — a two-way split, not a three-way one.
        Resolving the preview's backend with ``get_backend(backend_name)``
        instead of the ``"fts5"`` literal hands back ``KeywordBackend``, whose
        blocker is unconditionally ``None`` because that class persists
        nothing. The gate then never fires and athenaeum#1459 survives verbatim
        under this config, while the fts5 twin above still passes — which is
        exactly why that test cannot stand in for this one.
        """
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="keyword",
        )
        assert first.reindexed is True
        # Proof of the premise: a NON-vector name built an FTS5 index on disk.
        db = cache / "wiki-index.db"
        assert db.is_file(), "reindex maps every non-vector name to fts5"

        db.unlink()  # manifest stays, so the hash-diff alone still reports 0.

        second = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="keyword",
        )
        assert second.ingest.noop is True
        _assert_deferred_then_rebuilt(second, root, cache, "keyword")
        assert db.is_file()

        third = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="keyword",
        )
        assert third.reindex_would_change == 0 and third.reindexed is False

    def test_deleted_vector_collection_under_an_intact_manifest_is_rebuilt(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """Row 1 on the PRODUCTION backend: the fts5 twin above covers the
        ``wiki-index.db`` stat; this covers the vector backend's ``is_dir``
        on the collection dir.

        Worth its own test because it is the only vector blocker that is a
        filesystem check — the model and schema rows are both manifest-field
        comparisons, so neither would catch a missing ``stat``.
        """
        pytest.importorskip("chromadb")
        import shutil

        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert first.reindexed is True and first.backend == "vector"

        vector_dir = cache / "wiki-vectors"
        assert vector_dir.is_dir() and (cache / "vector-manifest.json").is_file()
        shutil.rmtree(vector_dir)  # the manifest stays.

        second = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert second.ingest.noop is True
        _assert_deferred_then_rebuilt(second, root, cache, "vector")
        assert vector_dir.is_dir()

        third = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert third.reindex_would_change == 0 and third.reindexed is False

    def test_embedding_model_swap_forces_a_reindex(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """Row 2, the most damaging in practice: the corpus stays embedded under
        the old model while queries embed under the new one. No error, no log
        line — just silently degraded retrieval, because every hash still
        matches.

        The manifest is edited directly rather than pointing the config at a
        real second model: the blocker compares recorded-vs-configured names,
        and this way no second sentence-transformer is ever downloaded.
        """
        pytest.importorskip("chromadb")
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert first.reindexed is True and first.backend == "vector"

        manifest = cache / "vector-manifest.json"
        payload = json.loads(manifest.read_text())
        real_model = payload["embedding_model"]
        payload["embedding_model"] = "superseded-model-v0"
        manifest.write_text(json.dumps(payload))

        second = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert second.ingest.noop is True
        assert json.loads(manifest.read_text())["embedding_model"] == "superseded-model-v0"
        _assert_deferred_then_rebuilt(second, root, cache, "vector")
        # The rebuild re-embedded under the configured model and re-stamped it.
        assert json.loads(manifest.read_text())["embedding_model"] == real_model

        third = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert third.reindex_would_change == 0 and third.reindexed is False

    def test_metadata_schema_roll_forces_a_reindex(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """Row 3: a metadata-schema roll (athenaeum#964) must re-embed every page,
        because a stat-matched incremental build never re-reads an unchanged
        page's frontmatter and would leave it on the old metadata shape.

        Same blind spot as the model swap — the contract changed, the bytes
        did not, so a hash-diff sees nothing to do.
        """
        pytest.importorskip("chromadb")
        from athenaeum.librarian import session_end
        from athenaeum.search import VectorBackend

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert first.reindexed is True

        manifest = cache / "vector-manifest.json"
        payload = json.loads(manifest.read_text())
        assert payload["metadata_schema_version"] == VectorBackend._METADATA_SCHEMA_VERSION
        payload["metadata_schema_version"] = 1  # a manifest from the old contract
        manifest.write_text(json.dumps(payload))

        second = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert second.ingest.noop is True
        assert json.loads(manifest.read_text())["metadata_schema_version"] == 1
        _assert_deferred_then_rebuilt(second, root, cache, "vector")
        assert (
            json.loads(manifest.read_text())["metadata_schema_version"]
            == VectorBackend._METADATA_SCHEMA_VERSION
        )

        third = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert third.reindex_would_change == 0 and third.reindexed is False

    # -- athenaeum#1472: the athenaeum#373 full-re-hash backstop on the idle path --
    #
    # The preview inherited athenaeum#370's stat pre-filter without athenaeum#373's
    # correction for it, so a content edit that preserved BOTH ``mtime`` and
    # ``size`` was never detected on the idle path — permanently, since nothing
    # else opens the gate for it. These pin the fix AND its self-limiting
    # property, which is what separates it from the naive ``prior=None``
    # override that would re-hash the whole corpus on every tick forever.

    @staticmethod
    def _age_full_rehash_stamp(manifest_path: Path, days: float) -> None:
        """Backdate the manifest's athenaeum#373 stamp by ``days``."""
        payload = json.loads(manifest_path.read_text())
        assert "last_full_rehash_at" in payload, (
            "the build must stamp last_full_rehash_at, or the backstop can "
            "never be cleared by the rebuild it triggers"
        )
        payload["last_full_rehash_at"] = time.time() - days * 86400.0
        manifest_path.write_text(json.dumps(payload))

    def test_elapsed_full_rehash_backstop_reindexes_then_settles(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """An elapsed backstop opens the gate for ONE tick, then closes it.

        Three consecutive ticks, asserted as reindex -> no-reindex -> no-reindex.
        The second and third are the point: the naive fix (having the preview
        pass ``prior=None`` when the manifest looks stale) would show
        reindex -> reindex -> reindex forever, because this function performs no
        writes and so can never clear its own trigger. Only the real build
        stamps ``last_full_rehash_at``, so routing the condition through the
        rebuild is what makes it self-limiting.
        """
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert first.reindexed is True

        settled = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert settled.reindex_would_change == 0 and settled.reindexed is False

        manifest = cache / "fts5-manifest.json"
        self._age_full_rehash_stamp(manifest, days=8.0)  # default max age is 7

        ticks = []
        for _ in range(3):
            ticks.append(
                session_end(
                    raw_root=root / "raw",
                    wiki_root=root / "wiki",
                    knowledge_root=root,
                    cache_dir=cache,
                    backend="fts5",
                )
            )

        assert all(t.ingest.noop is True for t in ticks)
        assert ticks[0].reindexed is True, (
            "an elapsed full-re-hash backstop must open the otherwise-idle gate"
        )
        assert ticks[0].reindex_would_change > 0
        assert [t.reindexed for t in ticks] == [True, False, False], (
            "the backstop is not self-limiting — the rebuild it triggered did "
            "not clear its own trigger, so every later tick reindexes too"
        )
        assert [t.reindex_would_change for t in ticks[1:]] == [0, 0]

    def test_stat_preserving_edit_is_caught_only_once_the_backstop_elapses(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """The failure the backstop exists for, plus its counter-example.

        A content edit with an identical ``size`` and a restored ``mtime`` is
        invisible to the athenaeum#370 stat pre-filter. WITHIN the interval that
        is correct and must stay so (otherwise the test would pass for any
        edit, proving nothing about the backstop); once the interval has
        elapsed it must be caught, and the stored hash must actually change.
        """
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"
        manifest = cache / "fts5-manifest.json"

        session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        page = root / "wiki" / "stat-trap.md"
        page.write_text("---\nname: Stat Trap\n---\n\nalpha body\n")
        session_end(  # picks the new page up the ordinary way
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        settled = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert settled.reindex_would_change == 0 and settled.reindexed is False

        before = json.loads(manifest.read_text())["hashes"]
        key = next(k for k in before if "stat-trap" in k)

        # The edit the stat pre-filter cannot see: same byte length, mtime and
        # atime restored to what they were.
        st = page.stat()
        edited = "---\nname: Stat Trap\n---\n\nbravo body\n"
        assert len(edited) == len(page.read_text())
        page.write_text(edited)
        os.utime(page, ns=(st.st_atime_ns, st.st_mtime_ns))

        # Counter-example: within the interval the build would not catch it
        # either, so the preview must not claim it would.
        within = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert within.reindex_would_change == 0 and within.reindexed is False
        assert json.loads(manifest.read_text())["hashes"][key] == before[key]

        self._age_full_rehash_stamp(manifest, days=8.0)

        caught = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert caught.ingest.noop is True
        assert caught.reindexed is True
        assert json.loads(manifest.read_text())["hashes"][key] != before[key], (
            "the backstop fired but the file was not actually re-hashed"
        )

        after = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert after.reindex_would_change == 0 and after.reindexed is False

    def test_full_rehash_backstop_applies_to_the_vector_manifest_too(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """The production backend reads a DIFFERENT manifest on a different
        path, and carries the identical athenaeum#373 backstop in its own
        ``build_index``. Both halves asserted here, not just fts5's."""
        pytest.importorskip("chromadb")
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert first.reindexed is True and first.backend == "vector"

        settled = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert settled.reindex_would_change == 0 and settled.reindexed is False

        self._age_full_rehash_stamp(cache / "vector-manifest.json", days=8.0)

        due = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert due.ingest.noop is True and due.reindexed is True

        after = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert after.reindex_would_change == 0 and after.reindexed is False

    def test_always_rehash_setting_does_not_wedge_the_idle_gate_open(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        """``full_rehash_max_age_days: 0`` means "re-hash on every build I run".

        It must NOT mean "run a build on every idle tick". No rebuild can clear
        a condition that is true again the instant after it is stamped, so
        honouring a non-positive interval in the preview would reintroduce the
        athenaeum#1458 every-tick rebuild — which is why the preview treats the
        backstop as a trigger only for a positive interval. The build still
        re-hashes everything on every build it actually performs.
        """
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        (root / "athenaeum.yaml").write_text(
            "librarian:\n  reindex:\n    full_rehash_max_age_days: 0\n"
        )
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )
        assert first.reindexed is True

        for _ in range(2):
            idle = session_end(
                raw_root=root / "raw",
                wiki_root=root / "wiki",
                knowledge_root=root,
                cache_dir=cache,
                backend="fts5",
            )
            assert idle.ingest.noop is True
            assert idle.reindex_would_change == 0
            assert idle.reindexed is False

    # -- athenaeum#1473: pin the embedding-model argument the preview passes --

    def test_configured_embedding_model_reaches_the_preview_backend(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """``_reindex_would_change`` must construct its backend with the
        CONFIGURED embedding model, not the default.

        The construction at that call site carries an in-code comment that it
        MUST mirror what ``reindex`` builds, and it is load-bearing in both
        directions: build under a configured model and preview under the
        default, and every idle tick sees a phantom model swap and rebuilds the
        whole index; build under the default and preview under a configured
        model, and a real swap is invisible. Until now no test used a
        non-default model at all — ``test_embedding_model_swap_forces_a_reindex``
        edits the stored manifest instead — so the ``embedding_model=`` keyword
        could be deleted outright and the whole suite would still pass.

        No second model is ever downloaded: the index is built under the
        default, only the CONFIG names the other one, and the preview is
        asserted to construct neither an embedding function nor a chromadb
        client while it runs.
        """
        pytest.importorskip("chromadb")
        import athenaeum.librarian as lib
        from athenaeum.search import VectorBackend
        from athenaeum.storage import load_config

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice Zhang", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        first = lib.session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="vector",
        )
        assert first.reindexed is True and first.backend == "vector"
        default_model = json.loads(
            (cache / "vector-manifest.json").read_text()
        )["embedding_model"]

        # Control: nothing is stale, so the settled preview reports zero. Any
        # non-zero below is therefore attributable to the model, not to drift.
        assert (
            lib._reindex_would_change(
                root,
                root / "wiki",
                cache_dir=cache,
                config=load_config(root),
                backend="vector",
            )
            == 0
        )

        configured = "sentence-transformers/all-mpnet-base-v2"
        assert configured != default_model
        (root / "athenaeum.yaml").write_text(
            f"vector:\n  embedding_model: {configured}\n"
        )

        def _boom(*_a: object, **_k: object) -> object:
            raise AssertionError(
                "the staleness preview must answer from the manifest alone — "
                "no embedding model, no chromadb client"
            )

        monkeypatch.setattr(VectorBackend, "_embedding_function", _boom)
        monkeypatch.setattr(VectorBackend, "_get_chromadb", _boom)

        with caplog.at_level(logging.INFO, logger="athenaeum.librarian"):
            delta = lib._reindex_would_change(
                root,
                root / "wiki",
                cache_dir=cache,
                config=load_config(root),
                backend="vector",
            )

        assert delta > 0, (
            "the corpus is embedded under a model the config no longer names, "
            "so the preview must report a reindex"
        )
        blocker_logs = "\n".join(
            r.getMessage() for r in caplog.records if "not reusable" in r.getMessage()
        )
        assert configured in blocker_logs, (
            "the preview resolved its backend without the configured embedding "
            f"model — blocker said: {blocker_logs!r}"
        )
        assert f"expected {default_model!r}" not in blocker_logs


# ---------------------------------------------------------------------------
# session-end CLI wrapper
# ---------------------------------------------------------------------------


class TestSessionEndCLI:
    def test_json_summary_shape_and_exit_zero(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        rc = main(
            [
                "session-end",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["command"] == "session-end"
        assert payload["mode"] == "incremental"
        assert payload["reindexed"] is True
        assert payload["reindex_pages"] >= 1
        assert payload["backend"] == "fts5"
        assert payload["exit_code"] == 0
        assert isinstance(payload["duration_ms"], int)
        # The nested ingest summary round-trips.
        assert payload["ingest"]["command"] == "ingest"
        assert payload["ingest"]["compiled"] == 1

    def test_vector_backend_without_chromadb_cli_exits_zero(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Issue athenaeum#2592, CLI-wrapper half: before this fix,
        ``cmd_session_end``'s own ``except Exception`` wrapper turned the
        ``ImportError`` out of ``librarian.reindex`` into
        ``{"error": "ImportError: Vector backend requires chromadb. ...",
        "exit_code": 1}`` -- exactly the failure the clean-machine report
        recorded for ``athenaeum session-end`` under the shipped
        ``search_backend: vector`` default. The library-level fallback
        (asserted in ``TestSessionEndComposition``) must reach all the way
        through this CLI wrapper to a clean exit 0.
        """
        from athenaeum.search import VectorBackend

        def _no_chromadb(self: VectorBackend) -> object:
            raise ImportError("No module named 'chromadb'")

        monkeypatch.setattr(VectorBackend, "_get_chromadb", _no_chromadb)

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        rc = main(
            [
                "session-end",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
                "--backend",
                "vector",
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert "error" not in payload
        assert payload["command"] == "session-end"
        assert payload["reindexed"] is True
        assert payload["backend"] == "fts5"
        assert payload["exit_code"] == 0

    def test_single_flight_lock_held(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from athenaeum.storage.runlock import RunLock

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice", "20240410T120000Z", "aabbccdd")

        with RunLock(root):  # hold the lock so session-end can't acquire it
            rc = main(
                [
                    "session-end",
                    "--path",
                    str(root),
                    "--cache-dir",
                    str(tmp_path / "c"),
                    "--backend",
                    "fts5",
                ]
            )
        assert rc == EXIT_LOCK_HELD
        assert "error" in capsys.readouterr().err.lower()


# ---------------------------------------------------------------------------
# End-to-end cross-agent recall — the issue athenaeum#350 acceptance criterion
# ---------------------------------------------------------------------------


class TestCrossAgentRecall:
    """Session A remembers → A's SessionEnd → session B recalls it.

    Demonstrates the ~24h gap is closed WITHOUT waiting for the nightly
    librarian: the fact is invisible to `recall` while it sits in `raw/`, and
    becomes recallable the moment A's `session_end` compiles + indexes it.
    """

    def test_remember_in_session_a_is_recallable_in_session_b(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from athenaeum import transcript_verify
        from athenaeum.librarian import session_end
        from athenaeum.mcp_server import remember_write

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"
        # Issue athenaeum#1728 Quine follow-up: session_end()'s best-effort
        # live-session-guard marker write resolves projects_root via
        # transcript_verify.default_projects_root() when the caller doesn't
        # thread one -- without this, that call scans the REAL
        # ~/.claude/projects on whatever machine runs this test.
        monkeypatch.setattr(
            transcript_verify, "default_projects_root", lambda: tmp_path / "projects"
        )

        # --- Session A: an agent remembers a structured (tier0) fact. It lands
        #     in raw/<session>/ only — recall reads wiki/, so it is invisible.
        content = (
            "---\n"
            "uid: p-9350\n"
            "type: person\n"
            "name: Marie Curie\n"
            "tags: [active]\n"
            "access: internal\n"
            "originSessionId: sess-A\n"
            "---\n\n"
            "Marie Curie pioneered research on radioactivity.\n"
        )
        msg = remember_write(
            root / "raw", content, source="sess-A", sources="user-stated:e2e"
        )
        assert msg.startswith("Saved to")
        # Pre-condition (the gap): raw file exists, but NO compiled wiki page.
        assert list((root / "raw" / "sess-A").glob("*.md"))
        assert not list((root / "wiki").glob("p-9350-*.md"))

        # --- Session A's SessionEnd: change-gated ingest + reindex, scoped to
        #     the originating session id (the cwc hook use-case).
        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            session="sess-A",
            cache_dir=cache,
            backend="fts5",
        )
        assert result.exit_code == 0
        assert result.ingest.new_or_changed == 1
        assert result.ingest.compiled == 1
        assert result.reindexed is True
        assert result.session == "sess-A"
        # No LLM: the structured entry compiled via tier0 passthrough.
        mock_anthropic.messages.create.assert_not_called()
        # The compiled, fully-resolved wiki page now exists.
        wiki_pages = list((root / "wiki").glob("p-9350-*.md"))
        assert wiki_pages, "session_end must compile the raw fact into wiki/"

        # --- Session B: a DIFFERENT agent recalls the fact via the shell recall
        #     path (same index the MCP `recall` tool reads). It is now found.
        capsys.readouterr()  # clear
        rc = main(
            [
                "recall",
                "Marie Curie",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert out.strip(), "session B recall returned no hits — gap not closed"
        assert "curie" in out.lower()


# ---------------------------------------------------------------------------
# Reference-determination wiring (issue athenaeum#711)
# ---------------------------------------------------------------------------


class TestSessionEndReferenceDetermination:
    """``session_end`` is the SessionEnd-hook entry point, so it is where
    per-session reference determination (referenced / pushed precision) is
    triggered — see ``athenaeum.push_metrics.run_reference_determination``.
    """

    def test_calls_reference_determination_when_session_given(
        self, tmp_path: Path, mock_anthropic: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import push_metrics, transcript_verify
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"
        # Issue athenaeum#1728 Quine follow-up: keep the live-session-guard
        # marker write (session given, not dry-run -- the same gate this
        # test's own reference-determination call sits behind) off the REAL
        # ~/.claude/projects.
        monkeypatch.setattr(
            transcript_verify, "default_projects_root", lambda: tmp_path / "projects"
        )

        calls: list[tuple[str, Path | None]] = []

        def _fake_run_reference_determination(
            session_id: str, *, cache_dir: Path | None = None, config: object = None, **_: object
        ) -> None:
            calls.append((session_id, cache_dir))
            return None

        monkeypatch.setattr(
            push_metrics, "run_reference_determination", _fake_run_reference_determination
        )

        session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            session="sess-ref-1",
            cache_dir=cache,
            backend="fts5",
        )

        assert calls == [("sess-ref-1", cache)]

    def test_skipped_when_no_session_id(
        self, tmp_path: Path, mock_anthropic: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import push_metrics
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"

        calls: list[str] = []
        monkeypatch.setattr(
            push_metrics,
            "run_reference_determination",
            lambda *a, **kw: calls.append(a[0] if a else kw.get("session_id", "")),
        )

        session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            session=None,
            cache_dir=cache,
            backend="fts5",
        )

        assert calls == []

    def test_skipped_on_dry_run(
        self, tmp_path: Path, mock_anthropic: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import push_metrics
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"

        calls: list[str] = []
        monkeypatch.setattr(
            push_metrics,
            "run_reference_determination",
            lambda *a, **kw: calls.append("called"),
        )

        session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            session="sess-dry",
            cache_dir=cache,
            backend="fts5",
            dry_run=True,
        )

        assert calls == []

    def test_real_reference_determination_never_breaks_session_end(
        self, tmp_path: Path, mock_anthropic: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end with the REAL (unmocked) push_metrics function: no push
        records and no transcript exist for this session id, so
        ``determine_references`` returns ``None`` internally — but
        ``session_end`` must still complete normally either way.
        """
        from athenaeum import transcript_verify
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"
        # Issue athenaeum#1728 Quine follow-up: same isolation as the sibling
        # test above -- this call is also session-given/not-dry-run, so the
        # live-session-guard marker write would otherwise scan the REAL
        # ~/.claude/projects too.
        monkeypatch.setattr(
            transcript_verify, "default_projects_root", lambda: tmp_path / "projects"
        )

        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            session="sess-no-transcript",
            cache_dir=cache,
            backend="fts5",
        )

        assert result.exit_code == 0
        assert result.session == "sess-no-transcript"


class TestSessionEndRecordsLiveSessionMarker:
    """``session_end`` stamps the live-session-guard marker (issue athenaeum#1728).

    Read by the move-then-retire pass (``athenaeum.retire`` via
    ``athenaeum.live_session_guard.is_live``) so a memory file's scope is
    treated as closed once its owning session's SessionEnd hook has run —
    regardless of transcript age.
    """

    def test_marker_written_for_sessions_own_scope(
        self, tmp_path: Path, mock_anthropic: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import transcript_verify
        from athenaeum.librarian import session_end
        from athenaeum.live_session_guard import marker_path

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"
        projects_root = tmp_path / "projects"
        scope = projects_root / "-Users-x-Code"
        scope.mkdir(parents=True)
        (scope / "sess-marker-1.jsonl").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(transcript_verify, "default_projects_root", lambda: projects_root)

        session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            session="sess-marker-1",
            cache_dir=cache,
            backend="fts5",
        )

        assert marker_path(cache, "-Users-x-Code").is_file()

    def test_no_marker_written_without_a_matching_transcript(
        self, tmp_path: Path, mock_anthropic: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import transcript_verify
        from athenaeum.librarian import session_end
        from athenaeum.live_session_guard import MARKER_DIRNAME

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"
        projects_root = tmp_path / "projects"  # no scope dirs at all
        monkeypatch.setattr(transcript_verify, "default_projects_root", lambda: projects_root)

        session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            session="sess-no-transcript-marker",
            cache_dir=cache,
            backend="fts5",
        )

        assert not (cache / MARKER_DIRNAME).exists()

    def test_skipped_on_dry_run(
        self, tmp_path: Path, mock_anthropic: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import transcript_verify
        from athenaeum.librarian import session_end
        from athenaeum.live_session_guard import MARKER_DIRNAME

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"
        projects_root = tmp_path / "projects"
        scope = projects_root / "-Users-x-Code"
        scope.mkdir(parents=True)
        (scope / "sess-marker-dry.jsonl").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(transcript_verify, "default_projects_root", lambda: projects_root)

        session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            session="sess-marker-dry",
            cache_dir=cache,
            backend="fts5",
            dry_run=True,
        )

        assert not (cache / MARKER_DIRNAME).exists()

    def test_marker_write_failure_never_breaks_session_end(
        self, tmp_path: Path, mock_anthropic: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import live_session_guard
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"

        def _boom(*_a: object, **_kw: object) -> None:
            raise RuntimeError("synthetic failure")

        monkeypatch.setattr(live_session_guard, "record_session_end", _boom)

        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            session="sess-marker-boom",
            cache_dir=cache,
            backend="fts5",
        )

        assert result.exit_code == 0


class TestSessionEndReferencesOnly:
    """`session-end --references-only` — determination without the corpus gate.

    Issue athenaeum#1566: the SessionEnd hook skips `session-end` entirely when
    no knowledge page changed, which also skips reference determination — a
    computation over the finished TRANSCRIPT that has nothing to do with the
    corpus. This mode is what the hook can call unconditionally instead.
    """

    @staticmethod
    def _seed_push_and_transcript(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        session: str,
        uid: str,
        *,
        transcript: str | None,
    ) -> Path:
        from athenaeum import push_metrics, transcript_verify

        cache = tmp_path / "cache"
        push_metrics.record_push(
            push_metrics.build_push_record(
                session_id=session,
                query="q",
                backend="fts5",
                hits=[
                    ("f.md", {"uid": uid}, push_metrics.estimate_tokens("b")),
                ]
            ),
            cache_dir=cache,
        )
        projects_root = tmp_path / "projects"
        scope = projects_root / "-scope"
        scope.mkdir(parents=True)
        if transcript is not None:
            (scope / f"{session}.jsonl").write_text(
                json.dumps({"type": "assistant", "message": {"content": transcript}}) + "\n"
            )
        monkeypatch.setattr(transcript_verify, "default_projects_root", lambda: projects_root)
        return cache

    def test_determines_without_ingest_or_reindex(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum import librarian, push_metrics

        root = _seed_knowledge_root(tmp_path)
        cache = self._seed_push_and_transcript(
            tmp_path, monkeypatch, "sess-ro-a", "uidroa11", transcript="uidroa11 was useful"
        )

        # AC1: no ingest, no reindex — calling either is the failure.
        def _never(*_a: object, **_k: object) -> None:
            raise AssertionError("--references-only must not run the ingest/reindex pass")

        monkeypatch.setattr(librarian, "session_end", _never)

        rc = main(
            [
                "session-end",
                "--references-only",
                "sess-ro-a",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
            ]
        )

        assert rc == 0
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["command"] == "session-end"
        assert payload["mode"] == "references-only"
        assert payload["outcome"] == push_metrics.REFERENCE_DETERMINED
        assert payload["referenced_count"] == 1
        assert payload["exit_code"] == 0
        rows = push_metrics._read_jsonl(push_metrics.reference_records_path(cache))
        assert [r["session_id"] for r in rows] == ["sess-ro-a"]

    def test_accepts_the_session_flag_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _seed_knowledge_root(tmp_path)
        cache = self._seed_push_and_transcript(
            tmp_path, monkeypatch, "sess-ro-b", "uidrob11", transcript="uidrob11 cited"
        )

        rc = main(
            [
                "session-end",
                "--references-only",
                "--session",
                "sess-ro-b",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
            ]
        )

        assert rc == 0
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["session"] == "sess-ro-b"

    def test_reports_non_zero_and_warns_when_determination_fails(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC2: a failure is visible — a WARNING naming session + cause, and a
        non-zero REPORTED status (the hook logs it; nothing is fatal)."""
        from athenaeum import push_metrics

        root = _seed_knowledge_root(tmp_path)
        cache = self._seed_push_and_transcript(
            tmp_path, monkeypatch, "sess-ro-c", "uidroc11", transcript=None
        )

        with caplog.at_level(logging.WARNING, logger="athenaeum.push_metrics"):
            rc = main(
                [
                    "session-end",
                    "--references-only",
                    "sess-ro-c",
                    "--path",
                    str(root),
                    "--cache-dir",
                    str(cache),
                ]
            )

        assert rc == 1
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["outcome"] == push_metrics.REFERENCE_UNDETERMINED
        assert payload["failed"] is True
        assert "sess-ro-c" in caplog.text
        assert push_metrics.REFERENCE_REASON_TRANSCRIPT_NOT_FOUND in caplog.text

    def test_missing_session_id_is_a_usage_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _seed_knowledge_root(tmp_path)

        rc = main(["session-end", "--references-only", "--path", str(root)])

        assert rc == 2
        assert "no session id" in capsys.readouterr().out

    def test_runs_even_while_the_run_lock_is_held(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Cheap enough to call unconditionally means it cannot queue behind
        the nightly run's single-flight lock — it mutates nothing that lock
        guards."""
        from athenaeum import push_metrics
        from athenaeum.storage.runlock import RunLock

        root = _seed_knowledge_root(tmp_path)
        cache = self._seed_push_and_transcript(
            tmp_path, monkeypatch, "sess-ro-d", "uidrod11", transcript="uidrod11 cited"
        )

        with RunLock(root):
            rc = main(
                [
                    "session-end",
                    "--references-only",
                    "sess-ro-d",
                    "--path",
                    str(root),
                    "--cache-dir",
                    str(cache),
                ]
            )

        assert rc == 0
        assert (
            json.loads(capsys.readouterr().out.strip().splitlines()[-1])["outcome"]
            == push_metrics.REFERENCE_DETERMINED
        )

    def test_hook_calling_both_paths_does_not_double_count(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_anthropic: MagicMock
    ) -> None:
        """AC3: on a corpus-changing session the hook runs BOTH this mode and
        the ordinary change-gated pass. One verdict, one record."""
        from athenaeum import push_metrics
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice", "20240410T120000Z", "aabbccdd")
        cache = self._seed_push_and_transcript(
            tmp_path, monkeypatch, "sess-ro-e", "uidroe11", transcript="uidroe11 cited"
        )

        rc = main(
            [
                "session-end",
                "--references-only",
                "sess-ro-e",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
            ]
        )
        assert rc == 0

        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            session="sess-ro-e",
            cache_dir=cache,
            backend="fts5",
        )

        assert result.exit_code == 0
        rows = push_metrics._read_jsonl(push_metrics.reference_records_path(cache))
        assert len(rows) == 1


# ---------------------------------------------------------------------------
# Issue athenaeum#1908 (AC2) — `session-end` is a no-op while quiesced
# ---------------------------------------------------------------------------


class TestSessionEndQuiesceGuard:
    """`session-end` must be a no-op while `athenaeum quiesce` is active
    (issue athenaeum#1908, building on the athenaeum#1898 sentinel): a
    SessionEnd-triggered ingest running inside a write lane's writer-lock
    hold is the same contention athenaeum#1898 closed off for the SCHEDULED
    ``ingest --if-triggered`` path -- this closes the identical gap for the
    hook-triggered path. Mirrors `test_kill_switch.py::TestSessionEndGuard`'s
    shape for the sibling (kill-switch) gate.
    """

    def test_noop_when_quiesce_active(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from datetime import timedelta

        import athenaeum._cmd_index as cmd_index
        import athenaeum.librarian as lib
        from athenaeum import quiesce
        from athenaeum.clock import now_iso

        root = tmp_path / "kb"
        root.mkdir()
        cache = tmp_path / "cache"
        state = quiesce.write_quiesce(
            root,
            holder="tristan@laptop",
            reason="backfilling person pages, hold the scheduler off",
            for_duration=timedelta(hours=1),
        )

        def _fail_session_end(*_a: object, **_k: object) -> None:
            raise AssertionError(
                "athenaeum.librarian.session_end must not run while quiesced"
            )

        monkeypatch.setattr(lib, "session_end", _fail_session_end)

        def _fail_acquire(*_a: object, **_k: object) -> None:
            raise AssertionError("the run lock must not be acquired while quiesced")

        monkeypatch.setattr(cmd_index, "_acquire_or_exit", _fail_acquire)

        rc = main(
            [
                "session-end",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
            ]
        )

        assert rc == 0
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["command"] == "session-end"
        assert payload["noop"] is True
        assert payload["reason"] == "quiesced"
        assert payload["holder"] == "tristan@laptop"
        assert payload["expires_at"] == now_iso(state.expires_at)

    def test_normal_path_when_no_sentinel(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """No sentinel present -- the quiesce gate must not fire. The full
        normal-path behavior (ingest + reindex composition, budgets, etc.)
        is already covered by `TestSessionEndCLI` and
        `TestSessionEndCLIDerivedBudgets`; this only pins that the NEW gate
        stays silent when nothing is quiesced."""
        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        rc = main(
            [
                "session-end",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
            ]
        )

        assert rc == 0
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload.get("reason") != "quiesced"
        assert payload["command"] == "session-end"
        assert payload["mode"] == "incremental"

    def test_expired_sentinel_is_not_a_noop(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Expiry is read-time (`read_quiesce_state`), so a stale sentinel
        left on disk by a crashed or forgotten lane must never wedge
        session-end forever."""
        from datetime import datetime, timedelta, timezone

        from athenaeum import quiesce

        root = _seed_knowledge_root(tmp_path)
        _write_tier0_raw(root, "p-0001", "Alice", "20240410T120000Z", "aabbccdd")
        cache = tmp_path / "cache"

        long_ago = datetime.now(timezone.utc) - timedelta(hours=5)
        quiesce.write_quiesce(
            root,
            holder="tristan@laptop",
            reason="stale sentinel from a crashed lane",
            for_duration=timedelta(hours=1),
            now=long_ago,
        )

        rc = main(
            [
                "session-end",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
            ]
        )

        assert rc == 0
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload.get("reason") != "quiesced"
        assert payload["command"] == "session-end"
        assert payload["mode"] == "incremental"

    def test_references_only_still_runs_while_quiesced(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """`--references-only` is exempt from BOTH the kill switch and the
        quiesce gate (issue athenaeum#1566's rationale applies identically
        here): it takes no lock and mutates only its own reference ledger,
        so an operator's writer-lock-contention quiesce must not suppress
        it either."""
        from datetime import timedelta

        from athenaeum import push_metrics, quiesce

        root = _seed_knowledge_root(tmp_path)
        cache = TestSessionEndReferencesOnly._seed_push_and_transcript(
            tmp_path,
            monkeypatch,
            "sess-quiesced-a",
            "uidqsc001",
            transcript="uidqsc001 was useful",
        )
        quiesce.write_quiesce(
            root,
            holder="tristan@laptop",
            reason="unrelated backfill",
            for_duration=timedelta(hours=1),
        )

        rc = main(
            [
                "session-end",
                "--references-only",
                "sess-quiesced-a",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
            ]
        )

        assert rc == 0
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["command"] == "session-end"
        assert payload["mode"] == "references-only"
        assert payload["outcome"] == push_metrics.REFERENCE_DETERMINED
        assert payload["referenced_count"] == 1


class TestSessionEndLiveness:
    """issue athenaeum#1422: `session_end` is the chosen automatic path for
    the post-merge push-telemetry liveness assertion — it is invoked by the
    cwc SessionEnd hook after every interactive session AND by the
    nightly-after-librarian path, both on the operator's own host where the
    push-telemetry ledger actually lives (unlike a fresh GitHub Actions
    runner, which would read INCONCLUSIVE forever). The assertion is
    read-only and must never affect `exit_code`.
    """

    def test_liveness_result_is_attached_and_summarized(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        from athenaeum import push_metrics
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"
        for i in range(push_metrics.LIVENESS_WINDOW):
            push_metrics.record_push(
                push_metrics.build_push_record(
                    session_id=f"s{i}",
                    query="q",
                    backend="fts5",
                    hits=[("f.md", {"uid": f"u{i}"}, push_metrics.estimate_tokens("b"))],
                ),
                cache_dir=cache,
            )

        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )

        assert result.liveness is not None
        assert result.liveness.outcome == push_metrics.LIVENESS_FAIL
        assert result.exit_code == 0  # never affects exit_code (read-and-assert only)
        summary = result.summary()
        assert summary["push_telemetry_liveness"]["outcome"] == push_metrics.LIVENESS_FAIL

    def test_liveness_pass_never_fails_session_end(
        self, tmp_path: Path, mock_anthropic: MagicMock
    ) -> None:
        from athenaeum import push_metrics
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"
        for i in range(push_metrics.LIVENESS_WINDOW - 1):
            push_metrics.record_push(
                push_metrics.build_push_record(
                    session_id=f"s{i}",
                    query="q",
                    backend="fts5",
                    hits=[("f.md", {"uid": f"u{i}"}, push_metrics.estimate_tokens("b"))],
                ),
                cache_dir=cache,
            )
        sidecar_record = push_metrics.build_push_record(
            session_id="s-sidecar",
            query="q",
            backend="fts5",
            hits=[
                ("f.md", {"uid": "u-sc"}, push_metrics.estimate_tokens("b")),
            ]
        )
        sidecar_record.source = "sidecar"
        push_metrics.record_push(sidecar_record, cache_dir=cache)

        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
        )

        assert result.liveness.outcome == push_metrics.LIVENESS_PASS
        assert result.exit_code == 0

    def test_runs_on_dry_run_too(self, tmp_path: Path, mock_anthropic: MagicMock) -> None:
        """Unlike reference determination (skipped on dry-run because it
        writes), liveness is a pure read and runs even on a preview call."""
        from athenaeum import push_metrics
        from athenaeum.librarian import session_end

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"

        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
            dry_run=True,
        )

        assert result.liveness is not None
        assert result.liveness.outcome == push_metrics.LIVENESS_INCONCLUSIVE


# ---------------------------------------------------------------------------
# Issue athenaeum#896 — derived inner budgets wired into cmd_session_end
# ---------------------------------------------------------------------------


class TestSessionEndCLIDerivedBudgets:
    """`cmd_session_end` (the CLI wrapper over `session_end`, registered as
    the ``session-end`` subcommand) must resolve its inner `max_runtime` from
    the outer SessionEnd wrapper timeout instead of falling through to the
    nightly-run `DEFAULT_MAX_RUNTIME`, and pass explicit, session-scoped-sized
    `max_files`/`max_api_calls` instead of the nightly-run defaults."""

    def test_cli_passes_derived_runtime_and_explicit_budgets(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import athenaeum.librarian as lib
        from athenaeum.storage import load_config

        root = _seed_knowledge_root(tmp_path)
        cache = tmp_path / "cache"

        # A small, explicit outer value so the derived inner is distinctive
        # (not coincidentally equal to DEFAULT_MAX_RUNTIME).
        monkeypatch.setenv("KNOWLEDGE_REBUILD_TIMEOUT", "300")
        monkeypatch.delenv("ATHENAEUM_SESSION_END_RUNTIME_MARGIN", raising=False)
        expected_max_runtime = lib.session_end_max_runtime(load_config(root))
        assert expected_max_runtime != lib.DEFAULT_MAX_RUNTIME
        assert expected_max_runtime < 300

        captured: dict[str, object] = {}
        real_session_end = lib.session_end

        def _spy(*args: object, **kwargs: object) -> object:
            captured.update(kwargs)
            return real_session_end(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(lib, "session_end", _spy)

        # No raw intake seeded. With no prior ingest-manifest stamp, `ingest`
        # still calls through to `run()` on this FIRST invocation (the
        # noop-skip only fires once a stamp exists) — `mock_anthropic` covers
        # the resulting startup gate. This test targets the CLI→session_end
        # kwarg wiring, not the compile itself.
        rc = main(
            [
                "session-end",
                "--path",
                str(root),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
            ]
        )

        assert rc == 0
        assert captured["max_runtime"] == expected_max_runtime
        assert captured["max_files"] == lib.SESSION_END_MAX_FILES
        assert captured["max_api_calls"] == lib.SESSION_END_MAX_API_CALLS


class TestSessionEndDryRunDoesNotTouchTheWitnessLedger:
    """`--dry-run` must not append a `session-close` line.

    The witness ledger is the one store in this repo where a spurious write
    cannot be undone: it is append-only and hash-chained, so deleting the
    line breaks every `prev` after it and the chain reads as tampered with
    from that point on. A dry run that permanently alters a tamper-evident
    log is the sharpest version of the thing `--dry-run` promises not to do,
    and the witness call sat above the dry-run check, unconditional.
    """

    def test_dry_run_writes_no_witness_line_while_a_real_run_does(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import sys

        src = str(Path(__file__).resolve().parent.parent / "src")
        sys.path.insert(0, src)
        try:
            from promptwitness import ledger as pw_ledger
        finally:
            sys.path.remove(src)

        root = _seed_knowledge_root(tmp_path)
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-dry-run")

        argv = [
            "session-end",
            "--path",
            str(root),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--backend",
            "fts5",
        ]

        assert main([*argv, "--dry-run"]) == 0
        assert pw_ledger.list_partitions(witness_dir) == []

        # Positive control: the same invocation WITHOUT --dry-run does write,
        # so the assertion above is about the dry-run gate and not about the
        # witness being disabled or misconfigured in this fixture.
        assert main(argv) == 0
        assert pw_ledger.list_partitions(witness_dir) != []


class TestSessionEndAnchorsBothModes:
    """Issue athenaeum#2156: both `session-end` modes (the compile path and
    `--references-only`) must run the anchor step BEFORE either branch,
    producing an `anchor` line covering the current witness chain head.
    """

    def test_compile_mode_anchors_the_head(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import sys

        src = str(Path(__file__).resolve().parent.parent / "src")
        sys.path.insert(0, src)
        try:
            from promptwitness import ledger as pw_ledger
        finally:
            sys.path.remove(src)

        root = _seed_knowledge_root(tmp_path)
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-anchor-compile")

        rc = main(
            [
                "session-end",
                "--path",
                str(root),
                "--cache-dir",
                str(tmp_path / "cache"),
                "--backend",
                "fts5",
            ]
        )

        assert rc == 0
        anchor_lines = [line for line in pw_ledger.iter_lines(witness_dir) if line.kind == "anchor"]
        assert anchor_lines
        assert any(line.extra.get("subject", "").startswith("witness:") for line in anchor_lines)

    def test_references_only_mode_also_anchors_the_head(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import sys

        src = str(Path(__file__).resolve().parent.parent / "src")
        sys.path.insert(0, src)
        try:
            from promptwitness import ledger as pw_ledger
        finally:
            sys.path.remove(src)

        root = _seed_knowledge_root(tmp_path)
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-anchor-refonly")

        rc = main(
            [
                "session-end",
                "--references-only",
                "s-anchor-refonly",
                "--path",
                str(root),
                "--cache-dir",
                str(tmp_path / "cache"),
            ]
        )

        assert rc == 0
        anchor_lines = [line for line in pw_ledger.iter_lines(witness_dir) if line.kind == "anchor"]
        assert anchor_lines
        assert any(line.extra.get("subject", "").startswith("witness:") for line in anchor_lines)

    def test_dry_run_still_does_not_anchor(
        self,
        tmp_path: Path,
        mock_anthropic: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The anchor step rides the SAME `--dry-run` exemption as the
        session-close line (both are ledger writes)."""
        import sys

        src = str(Path(__file__).resolve().parent.parent / "src")
        sys.path.insert(0, src)
        try:
            from promptwitness import ledger as pw_ledger
        finally:
            sys.path.remove(src)

        root = _seed_knowledge_root(tmp_path)
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-anchor-dry-run")

        rc = main(
            [
                "session-end",
                "--path",
                str(root),
                "--cache-dir",
                str(tmp_path / "cache"),
                "--backend",
                "fts5",
                "--dry-run",
            ]
        )

        assert rc == 0
        assert pw_ledger.list_partitions(witness_dir) == []


# ---------------------------------------------------------------------------
# Issue athenaeum#896 — derived inner deadline trips the graceful-stop path
# ---------------------------------------------------------------------------


class TestSessionEndDerivedDeadlineGracefulStop:
    """A SessionEnd run that trips its DERIVED inner deadline (outer
    `KNOWLEDGE_REBUILD_TIMEOUT` minus margin) must exit through the SAME
    graceful-stop path the nightly run uses (issue athenaeum#396/athenaeum#337): partial
    progress committed, remaining raw left on disk for the next run, and a
    resumable EXIT_GRACEFUL_PARTIAL (75, issue athenaeum#897) exit — instead of
    running unbounded until the wrapper's external `timeout --signal=TERM`
    kills it (that external-kill path keeps exit code 124, unchanged by
    athenaeum#897). Drives `session_end()` end-to-end with the SAME FakeClock +
    writing-`process_one` harness `test_librarian_deadline.py` uses for the
    equivalent `run()`-level test
    (`test_entity_loop_deadline_defers_and_exits_75`)."""

    def test_derived_deadline_trips_graceful_stop_partial_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.librarian import (
            EXIT_GRACEFUL_PARTIAL,
            session_end,
            session_end_max_runtime,
        )

        # Same fixture shape (freeform, non-tier0 raw — routes through the
        # real entity loop) as the run()-level deadline test.
        root = _entity_seed_knowledge_root(tmp_path, n_files=3)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)
        monkeypatch.setenv("KNOWLEDGE_REBUILD_TIMEOUT", "1000")
        monkeypatch.delenv("ATHENAEUM_SESSION_END_RUNTIME_MARGIN", raising=False)
        # Issue athenaeum#898: isolate this run-level-deadline test from the new
        # per-file wall-clock bound — see the identical note in
        # test_librarian_deadline.py::test_entity_loop_deadline_defers_and_exits_75.
        monkeypatch.setenv("ATHENAEUM_RAW_FILE_MAX_RUNTIME_SECONDS", "999999")

        derived = session_end_max_runtime({})  # outer=1000, default margin -> 880
        assert derived < 1000

        clock = _FakeClock(start=0.0)
        monkeypatch.setattr("athenaeum.librarian.time.monotonic", clock.monotonic)

        def _bump() -> None:
            clock.now = derived + 5000.0

        monkeypatch.setattr(
            "athenaeum.librarian.process_one",
            _writing_process_one_factory(root / "wiki", bump_clock=_bump, bump_after=1),
        )

        cache = tmp_path / "cache"
        result = session_end(
            raw_root=root / "raw",
            wiki_root=root / "wiki",
            knowledge_root=root,
            cache_dir=cache,
            backend="fts5",
            max_runtime=derived,
            max_api_calls=100,
        )

        # Resumable graceful-partial exit (issue athenaeum#897), propagated
        # through IngestResult.exit_code -> SessionEndResult.exit_code.
        assert result.exit_code == EXIT_GRACEFUL_PARTIAL
        # athenaeum#3042: a non-zero compile no longer skips the index; the
        # pages committed so far are whole files, so the index catches up.
        assert result.reindexed is True
        # Partial progress committed; nothing left uncommitted.
        assert _porcelain(root) == ""
        assert _last_subject(root).startswith("librarian: processed 1 file(s)")
        assert (root / "wiki" / "entity-1.md").exists()
        assert not (root / "wiki" / "entity-2.md").exists()
        remaining = sorted((root / "raw" / "sessions").glob("2024041*.md"))
        assert len(remaining) == 2, "deferred intake must remain on disk for the next run"
