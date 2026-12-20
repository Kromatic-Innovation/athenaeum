"""Tests for the athenaeum CLI command dispatch."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from athenaeum.cli import build_parser, main
from tests.env_contract import require


@pytest.fixture
def knowledge_with_wiki(tmp_path: Path) -> Path:
    knowledge = tmp_path / "knowledge"
    wiki = knowledge / "wiki"
    wiki.mkdir(parents=True)

    (wiki / "lean-startup.md").write_text(
        "---\n"
        "name: Lean Startup\n"
        "tags: [methodology]\n"
        "description: Build-measure-learn methodology\n"
        "---\n\n"
        "The Lean Startup methodology.\n"
    )
    (wiki / "customer-development.md").write_text(
        "---\n"
        "name: Customer Development\n"
        "tags: [methodology]\n"
        "description: Steve Blank's framework\n"
        "---\n\n"
        "Customer development is a four-step framework.\n"
    )
    return knowledge


class TestReindex:
    def test_builds_fts5_index(
        self,
        knowledge_with_wiki: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cache = tmp_path / "cache"
        rc = main(
            [
                "reindex",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "FTS5 index rebuilt (incremental): 2 pages" in out
        assert (cache / "wiki-index.db").exists()

    def test_reads_backend_from_config(
        self,
        knowledge_with_wiki: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        (knowledge_with_wiki / "athenaeum.yaml").write_text(
            "auto_recall: true\nsearch_backend: fts5\n"
        )
        cache = tmp_path / "cache"
        rc = main(
            [
                "reindex",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(cache),
            ]
        )
        assert rc == 0
        assert "FTS5 index rebuilt" in capsys.readouterr().out

    def test_full_flag_reports_full_mode(
        self,
        knowledge_with_wiki: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cache = tmp_path / "cache"
        rc = main(
            [
                "reindex",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
                "--full",
            ]
        )
        assert rc == 0
        assert "FTS5 index rebuilt (full):" in capsys.readouterr().out

    def test_defaults_to_vector_when_no_config(
        self,
        knowledge_with_wiki: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Issue athenaeum#1825: ``vector`` is the shipped default when
        ``athenaeum.yaml`` names no ``search_backend`` (see
        ``test_reads_backend_from_config`` above for the ``fts5`` opt-out via
        explicit config)."""
        require("vector_backend")
        cache = tmp_path / "cache"
        rc = main(
            [
                "reindex",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(cache),
            ]
        )
        assert rc == 0
        assert "Vector index rebuilt" in capsys.readouterr().out

    def test_missing_wiki_returns_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        nonexistent = tmp_path / "does-not-exist"
        rc = main(
            [
                "reindex",
                "--path",
                str(nonexistent),
                "--cache-dir",
                str(tmp_path / "cache"),
                "--backend",
                "fts5",
            ]
        )
        assert rc == 1
        assert "Wiki directory not found" in capsys.readouterr().err

    def test_unknown_backend_returns_error(
        self,
        knowledge_with_wiki: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        (knowledge_with_wiki / "athenaeum.yaml").write_text(
            "auto_recall: true\nsearch_backend: nonsense\n"
        )
        rc = main(
            [
                "reindex",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(tmp_path / "cache"),
            ]
        )
        assert rc == 1
        assert "Unknown search backend" in capsys.readouterr().err

    def test_rebuild_index_alias_is_not_registered(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Issue athenaeum#2459: the `rebuild-index` back-compat alias for
        `reindex` is removed with no deprecation period. argparse must treat
        it as removed — exit 2, one line on stderr naming `reindex` — and
        not dispatch to the `reindex` handler."""
        parser = build_parser()
        top = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        assert "rebuild-index" not in top.choices
        assert "reindex" in top.choices

        assert main(["rebuild-index", "--path", "/nonexistent"]) == 2
        err = capsys.readouterr().err
        assert "`athenaeum rebuild-index` was removed in 0.24.0" in err
        assert "use `athenaeum reindex`" in err


class TestServe:
    """`athenaeum serve` must forward the configured search_backend + cache_dir
    to create_server so the MCP `recall` tool uses the vector index when the
    user has configured `search_backend: vector`. Regression guard against the
    bug where serve hard-coded defaults (keyword) and silently ignored
    athenaeum.yaml."""

    def test_serve_reads_vector_backend_from_config(
        self, knowledge_with_wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        require("vector_backend")
        (knowledge_with_wiki / "athenaeum.yaml").write_text(
            "auto_recall: true\nsearch_backend: vector\n"
        )
        captured: dict[str, object] = {}

        class _FakeServer:
            def run(self) -> None:
                raise KeyboardInterrupt

        def _fake_create_server(**kwargs: object) -> _FakeServer:
            captured.update(kwargs)
            return _FakeServer()

        import athenaeum.mcp_server as mcp_mod

        monkeypatch.setattr(mcp_mod, "create_server", _fake_create_server)

        rc = main(["serve", "--path", str(knowledge_with_wiki)])
        assert rc == 0
        assert captured["search_backend"] == "vector"
        assert captured["wiki_root"] == knowledge_with_wiki / "wiki"
        assert captured["raw_root"] == knowledge_with_wiki / "raw"
        assert captured["cache_dir"] is not None

    def test_serve_defaults_to_vector_from_config_defaults(
        self, knowledge_with_wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#1825: ``vector`` is the shipped default when
        ``athenaeum.yaml`` names no ``search_backend``."""
        captured: dict[str, object] = {}

        class _FakeServer:
            def run(self) -> None:
                raise KeyboardInterrupt

        def _fake_create_server(**kwargs: object) -> _FakeServer:
            captured.update(kwargs)
            return _FakeServer()

        import athenaeum.mcp_server as mcp_mod

        monkeypatch.setattr(mcp_mod, "create_server", _fake_create_server)

        rc = main(["serve", "--path", str(knowledge_with_wiki)])
        assert rc == 0
        assert captured["search_backend"] == "vector"

    def test_serve_honors_fts5_opt_out_from_config(
        self, knowledge_with_wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#1825: an explicit ``search_backend: fts5`` in
        ``athenaeum.yaml`` still opts a ``serve`` invocation out of the
        shipped ``vector`` default."""
        (knowledge_with_wiki / "athenaeum.yaml").write_text(
            "auto_recall: true\nsearch_backend: fts5\n"
        )
        captured: dict[str, object] = {}

        class _FakeServer:
            def run(self) -> None:
                raise KeyboardInterrupt

        def _fake_create_server(**kwargs: object) -> _FakeServer:
            captured.update(kwargs)
            return _FakeServer()

        import athenaeum.mcp_server as mcp_mod

        monkeypatch.setattr(mcp_mod, "create_server", _fake_create_server)

        rc = main(["serve", "--path", str(knowledge_with_wiki)])
        assert rc == 0
        assert captured["search_backend"] == "fts5"

    def test_serve_honors_knowledge_path_env_vars(
        self, knowledge_with_wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#355: KNOWLEDGE_RAW_PATH / KNOWLEDGE_WIKI_PATH override the
        raw/wiki roots individually so `athenaeum serve` is a drop-in
        replacement for the legacy standalone knowledge-mcp server, whose
        MCP config pins those env vars. The raw folder must lie inside
        ``<knowledge-root>/raw`` (athenaeum#3919)."""
        alt_raw = knowledge_with_wiki / "raw" / "alt-raw"
        alt_wiki = knowledge_with_wiki / "alt-wiki"
        alt_raw.mkdir(parents=True)
        alt_wiki.mkdir()
        monkeypatch.setenv("KNOWLEDGE_RAW_PATH", str(alt_raw))
        monkeypatch.setenv("KNOWLEDGE_WIKI_PATH", str(alt_wiki))

        captured: dict[str, object] = {}

        class _FakeServer:
            def run(self) -> None:
                raise KeyboardInterrupt

        def _fake_create_server(**kwargs: object) -> _FakeServer:
            captured.update(kwargs)
            return _FakeServer()

        import athenaeum.mcp_server as mcp_mod

        monkeypatch.setattr(mcp_mod, "create_server", _fake_create_server)

        rc = main(["serve", "--path", str(knowledge_with_wiki)])
        assert rc == 0
        assert captured["raw_root"] == alt_raw.resolve()
        assert captured["wiki_root"] == alt_wiki.resolve()

    def test_serve_env_vars_absent_uses_path_derived_roots(
        self, knowledge_with_wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without the env vars, raw/wiki derive from --path (unchanged
        default behavior)."""
        monkeypatch.delenv("KNOWLEDGE_RAW_PATH", raising=False)
        monkeypatch.delenv("KNOWLEDGE_WIKI_PATH", raising=False)

        captured: dict[str, object] = {}

        class _FakeServer:
            def run(self) -> None:
                raise KeyboardInterrupt

        def _fake_create_server(**kwargs: object) -> _FakeServer:
            captured.update(kwargs)
            return _FakeServer()

        import athenaeum.mcp_server as mcp_mod

        monkeypatch.setattr(mcp_mod, "create_server", _fake_create_server)

        rc = main(["serve", "--path", str(knowledge_with_wiki)])
        assert rc == 0
        assert captured["raw_root"] == knowledge_with_wiki / "raw"
        assert captured["wiki_root"] == knowledge_with_wiki / "wiki"

    def test_serve_missing_path_renders_path_in_message(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Regression guard for v0.2.0 bug where the 'run athenaeum init'
        hint printed the literal placeholder `{args.path}` because the
        f-string prefix was missing. First-adopter-facing error message —
        if this line drifts back to a non-f-string, pre-init users see
        the unrendered template and lose trust."""
        missing = tmp_path / "no-such-knowledge"
        rc = main(["serve", "--path", str(missing)])
        out = capsys.readouterr().out
        assert rc == 1
        assert str(missing) in out
        assert "{args.path}" not in out


class TestWarnIfBackendCacheMissing:
    """All four branches of ``_warn_if_backend_cache_missing``.

    First-adopter pain point from the v0.2.0 review: ``search_backend:
    vector`` in ``athenaeum.yaml`` but only an fts5 cache on disk (common
    when a user flips backends but forgets to rebuild). The MCP recall
    tool silently returns zero hits. The warning on ``athenaeum serve``
    startup is the only early signal — if any of these branches stops
    emitting, the silent-zero-hits UX regresses. Capture via ``capsys``
    because the warning goes to stderr.
    """

    def test_keyword_backend_no_op(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum._cmd_serve import _warn_if_backend_cache_missing

        _warn_if_backend_cache_missing("keyword", tmp_path)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert (
            captured.err == ""
        ), "keyword backend has no on-disk cache — warning would be noise"

    def test_fts5_missing_cache_warns(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum._cmd_serve import _warn_if_backend_cache_missing

        _warn_if_backend_cache_missing("fts5", tmp_path)
        err = capsys.readouterr().err
        assert "search_backend=fts5" in err
        assert "reindex" in err

    def test_fts5_present_cache_silent(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum._cmd_serve import _warn_if_backend_cache_missing

        (tmp_path / "wiki-index.db").write_bytes(b"")
        _warn_if_backend_cache_missing("fts5", tmp_path)
        assert capsys.readouterr().err == ""

    def test_vector_missing_cache_warns(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pytest.importorskip("chromadb")  # absent: vector falls back to fts5
        from athenaeum._cmd_serve import _warn_if_backend_cache_missing

        _warn_if_backend_cache_missing("vector", tmp_path)
        err = capsys.readouterr().err
        assert "search_backend=vector" in err
        assert "reindex" in err

    def test_vector_present_cache_silent(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pytest.importorskip("chromadb")  # absent: vector falls back to fts5
        from athenaeum._cmd_serve import _warn_if_backend_cache_missing

        (tmp_path / "wiki-vectors").mkdir()
        _warn_if_backend_cache_missing("vector", tmp_path)
        assert capsys.readouterr().err == ""

    def test_vector_without_chromadb_checks_the_fts5_index(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """athenaeum#2780: vector falls back to fts5; its index is the one judged."""
        import importlib.util

        from athenaeum._cmd_serve import _warn_if_backend_cache_missing

        real = importlib.util.find_spec
        monkeypatch.setattr(
            importlib.util,
            "find_spec",
            lambda name, *a, **k: None if name == "chromadb" else real(name, *a, **k),
        )
        (tmp_path / "wiki-index.db").write_bytes(b"")
        _warn_if_backend_cache_missing("vector", tmp_path)
        assert capsys.readouterr().err == ""

    def test_vector_without_chromadb_and_no_fts5_index_warns(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import importlib.util

        from athenaeum._cmd_serve import _warn_if_backend_cache_missing

        real = importlib.util.find_spec
        monkeypatch.setattr(
            importlib.util,
            "find_spec",
            lambda name, *a, **k: None if name == "chromadb" else real(name, *a, **k),
        )
        # A leftover vector dir must not satisfy the check: it is not what serves.
        (tmp_path / "wiki-vectors").mkdir()
        _warn_if_backend_cache_missing("vector", tmp_path)
        err = capsys.readouterr().err
        assert "search_backend=fts5" in err
        assert "wiki-index.db" in err
        assert "reindex" in err

    def test_vector_with_chromadb_still_judges_the_vector_dir(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import importlib.util

        from athenaeum._cmd_serve import _warn_if_backend_cache_missing

        monkeypatch.setattr(importlib.util, "find_spec", lambda *a, **k: object())
        (tmp_path / "wiki-index.db").write_bytes(b"")
        _warn_if_backend_cache_missing("vector", tmp_path)
        assert "search_backend=vector" in capsys.readouterr().err

    def test_unknown_backend_warns(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum._cmd_serve import _warn_if_backend_cache_missing

        _warn_if_backend_cache_missing("sphinx", tmp_path)
        err = capsys.readouterr().err
        assert "unknown search_backend" in err
        assert "'sphinx'" in err


class TestStopwords:
    """`athenaeum stopwords` is the canonical source of the stopword list —
    shell hooks read it instead of hard-coding their own copy. Regression
    guard for issue athenaeum#46: the two copies must stay in sync."""

    def test_prints_one_word_per_line_sorted(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = main(["stopwords"])
        assert rc == 0
        out = capsys.readouterr().out
        lines = out.strip().splitlines()
        assert lines == sorted(lines), "Output must be sorted for determinism"
        assert len(lines) > 50, "Stopword list should be non-trivial"
        assert "the" in lines
        assert "thanks" in lines

    def test_matches_search_module_constant(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum.search import STOPWORDS

        rc = main(["stopwords"])
        assert rc == 0
        out = capsys.readouterr().out
        assert out.strip().splitlines() == list(STOPWORDS), (
            "CLI output must match search.STOPWORDS exactly — divergence "
            "silently degrades the shell-hook fallback extractor."
        )


class TestTestMcp:
    def test_all_steps_pass_with_fastmcp_available(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pytest.importorskip("fastmcp")
        rc = main(["test-mcp"])
        captured = capsys.readouterr()
        assert rc == 0, f"stdout: {captured.out}\nstderr: {captured.err}"
        assert "PASS  remember_write" in captured.out
        assert "PASS  recall_search (keyword)" in captured.out
        assert "PASS  create_server (FastMCP)" in captured.out
        assert "3 passed, 0 failed" in captured.out

    def test_smoke_remember_declares_provenance(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The smoke test passes ``sources``, so it must not trip the
        issue-athenaeum#90 "no `sources` supplied" warning the server logs for
        provenance-less writes (v0.7.3 release-gate review)."""
        import logging

        pytest.importorskip("fastmcp")
        with caplog.at_level(logging.WARNING, logger="athenaeum.mcp_server"):
            rc = main(["test-mcp"])
        assert rc == 0
        assert not [
            r for r in caplog.records if "no `sources` supplied" in r.getMessage()
        ]

    def test_keep_flag_preserves_temp_dir(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pytest.importorskip("fastmcp")
        rc = main(["test-mcp", "--keep"])
        captured = capsys.readouterr()
        assert rc == 0
        assert "Temp dir preserved at:" in captured.out

        marker = "Temp dir preserved at: "
        line = next(
            line for line in captured.out.splitlines() if line.startswith(marker)
        )
        kept_dir = Path(line[len(marker) :].strip())
        try:
            assert kept_dir.is_dir()
            assert (kept_dir / "wiki" / "test-page.md").is_file()
            assert list((kept_dir / "raw" / "test-mcp").glob("*.md"))
        finally:
            import shutil

            shutil.rmtree(kept_dir, ignore_errors=True)

    def test_reports_fastmcp_missing(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import athenaeum.mcp_server as mcp_mod

        def _raise(*_a: object, **_k: object) -> None:
            raise ImportError("no module named 'fastmcp'")

        monkeypatch.setattr(mcp_mod, "create_server", _raise)
        rc = main(["test-mcp"])
        captured = capsys.readouterr()
        assert rc == 1
        assert "FAIL  create_server" in captured.err
        assert "pip install athenaeum[mcp]" in captured.err
        assert "2 passed, 1 failed" in captured.out


class TestRecall:
    """`athenaeum recall <query>` subcommand (issue athenaeum#71). Shell-accessible
    wrapper around the MCP recall tool — used by validation harnesses and
    operator debugging. Output contract: one tab-separated hit per line,
    ``<score>\\t<filename>\\t<preview>``."""

    def test_keyword_backend_prints_tab_separated_hits(
        self,
        knowledge_with_wiki: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc = main(
            [
                "recall",
                "lean startup",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(tmp_path / "cache"),
                "--backend",
                "keyword",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        lines = [line for line in out.splitlines() if line.strip()]
        assert lines, "expected at least one hit"
        # First hit should be the lean-startup page.
        first = lines[0].split("\t")
        assert len(first) == 3, f"expected 3 tab-separated fields, got: {first!r}"
        score_str, filename, preview = first
        float(score_str)  # parseable as float
        assert filename == "lean-startup.md"
        assert "Lean Startup" in preview

    def test_empty_result_prints_one_line_on_stderr(
        self,
        knowledge_with_wiki: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Issue athenaeum#3043: no match is distinguishable from broken; stdout
        # stays empty (parsed contract) and the exit code stays 0.
        rc = main(
            [
                "recall",
                "zzzzqqqq",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(tmp_path / "cache"),
                "--backend",
                "keyword",
            ]
        )
        captured = capsys.readouterr()
        assert rc == 0
        assert captured.out == ""
        err_lines = [ln for ln in captured.err.splitlines() if ln.strip()]
        assert len(err_lines) == 1
        assert "nothing matched" in err_lines[0]
        assert "doctor" not in err_lines[0]

    def test_empty_result_missing_index_points_to_doctor(
        self,
        knowledge_with_wiki: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc = main(
            [
                "recall",
                "lean startup",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(tmp_path / "never-built-cache"),
                "--backend",
                "fts5",
            ]
        )
        captured = capsys.readouterr()
        assert rc == 0
        assert captured.out == ""
        assert "athenaeum doctor" in captured.err

    def test_raw_intake_hit_is_marked_uncompiled(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "compiled.md").write_text(
            "---\nuid: c1\ntype: reference\nname: Compiled\n---\n\n"
            "Zebrafish husbandry notes.\n"
        )
        raw = knowledge / "raw" / "auto-memory"
        raw.mkdir(parents=True)
        (raw / "note.md").write_text(
            "---\nuid: r1\ntype: auto-memory\nname: Note\n---\n\n"
            "Zebrafish raw note.\n"
        )
        (knowledge / "athenaeum.yaml").write_text(
            "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n"
        )
        cache = str(tmp_path / "cache")
        assert main(
            ["reindex", "--path", str(knowledge), "--cache-dir", cache, "--backend", "fts5"]
        ) == 0
        capsys.readouterr()
        rc = main(
            [
                "recall",
                "zebrafish",
                "--path",
                str(knowledge),
                "--cache-dir",
                cache,
                "--backend",
                "fts5",
            ]
        )
        assert rc == 0
        rows = [ln.split("\t") for ln in capsys.readouterr().out.splitlines() if ln]
        by_name = {r[1]: r for r in rows}
        raw_rows = [r for n, r in by_name.items() if n.endswith("note.md")]
        assert raw_rows, rows
        assert all(len(r) == 3 for r in rows)
        assert raw_rows[0][2].startswith("[uncompiled] ")
        assert not by_name["compiled.md"][2].startswith("[uncompiled]")

    def test_top_k_limits_output(
        self,
        knowledge_with_wiki: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc = main(
            [
                "recall",
                "methodology framework",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(tmp_path / "cache"),
                "--backend",
                "keyword",
                "--top-k",
                "1",
            ]
        )
        assert rc == 0
        lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
        assert len(lines) <= 1

    def test_type_filter_narrows_results(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Issue athenaeum#964: `--type` on the shell-accessible `recall` command,
        # exercising the same backend.query(type_filter=...) path as the MCP
        # tool.
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "alice.md").write_text(
            "---\nuid: u1\ntype: person\nname: Alice\n---\n\n"
            "Alice practices lean startup.\n"
        )
        (wiki / "acme.md").write_text(
            "---\nuid: u2\ntype: company\nname: Acme Corp\n---\n\n"
            "Acme Corp practices lean startup.\n"
        )
        rc = main(
            [
                "recall",
                "lean startup",
                "--path",
                str(knowledge),
                "--cache-dir",
                str(tmp_path / "cache"),
                "--backend",
                "keyword",
                "--type",
                "company",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "acme.md" in out
        assert "alice.md" not in out

    def test_unrecognized_type_filter_names_known_classes(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "acme.md").write_text(
            "---\nuid: u2\ntype: company\nname: Acme Corp\n---\n\n"
            "Acme Corp practices lean startup.\n"
        )
        rc = main(
            [
                "recall",
                "lean startup",
                "--path",
                str(knowledge),
                "--cache-dir",
                str(tmp_path / "cache"),
                "--backend",
                "keyword",
                "--type",
                "no-such-class",
            ]
        )
        assert rc == 0
        err = capsys.readouterr().err
        assert "not a recognized entity class" in err
        assert "company" in err

    def test_missing_wiki_returns_error(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc = main(
            [
                "recall",
                "anything",
                "--path",
                str(tmp_path / "nope"),
                "--cache-dir",
                str(tmp_path / "cache"),
                "--backend",
                "keyword",
            ]
        )
        assert rc == 1
        assert "Wiki directory not found" in capsys.readouterr().err

    def test_fts5_backend_uses_prebuilt_index(
        self,
        knowledge_with_wiki: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Recall with fts5 must use the on-disk cache the user built with
        ``athenaeum reindex``. Regression guard: if the handler
        silently falls back to keyword when the fts5 index is missing,
        validation harnesses reading `athenaeum.yaml: vector` would see
        wrong results."""
        cache = tmp_path / "cache"
        rc = main(
            [
                "reindex",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
            ]
        )
        assert rc == 0
        capsys.readouterr()  # drain reindex output

        rc = main(
            [
                "recall",
                "lean",
                "--path",
                str(knowledge_with_wiki),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        lines = [line for line in out.splitlines() if line.strip()]
        assert any("lean-startup.md" in line for line in lines)


class TestIngestAnswers:
    """`athenaeum ingest-answers` subcommand (issue athenaeum#61)."""

    def test_missing_knowledge_dir_returns_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = main(["ingest-answers", "--path", str(tmp_path / "nope")])
        assert rc == 1
        assert "Knowledge directory not found" in capsys.readouterr().err

    def test_noop_on_empty_pending_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "wiki").mkdir()
        (tmp_path / "raw").mkdir()
        rc = main(["ingest-answers", "--path", str(tmp_path)])
        assert rc == 0
        assert "Ingested 0" in capsys.readouterr().out

    def test_provider_misconfig_fails_loud_not_offline_fallback(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Issue athenaeum#540 (M14): a provider misconfiguration (a typo'd backend name)
        # must NOT be swallowed into the offline fallback + exit 0. It must
        # print the error and exit nonzero — the silent-backend-fallback the
        # provider module forbids in writing.
        (tmp_path / "wiki").mkdir()
        (tmp_path / "raw").mkdir()
        monkeypatch.setenv("ATHENAEUM_LLM_PROVIDER", "bogus-backend")
        rc = main(["ingest-answers", "--path", str(tmp_path)])
        assert rc == 1
        assert "bogus-backend" in capsys.readouterr().err

    def test_reresolve_provider_misconfig_fails_loud(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Issue athenaeum#540 (M14): the same fail-loud guarantee on the sibling
        # `reresolve-questions` write path.
        (tmp_path / "wiki").mkdir()
        (tmp_path / "raw").mkdir()
        monkeypatch.setenv("ATHENAEUM_LLM_PROVIDER", "bogus-backend")
        rc = main(["reresolve-questions", "--path", str(tmp_path)])
        assert rc == 1
        assert "bogus-backend" in capsys.readouterr().err

    def test_ingests_answered_block(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        wiki = tmp_path / "wiki"
        raw = tmp_path / "raw"
        wiki.mkdir()
        raw.mkdir()
        # Issue athenaeum#1804: the source ref must resolve, or this
        # non-empty-answer/detector-raised block is now HELD instead of
        # archived — this test is about the CLI summary line, not the hold
        # path, so give it a resolvable source.
        (raw / "sessions").mkdir()
        (raw / "sessions" / "test.md").write_text("Acme Corp notes.\n", encoding="utf-8")
        (wiki / "_pending_questions.md").write_text(
            "# Pending Questions\n\n"
            '## [2026-04-20] Entity: "Acme Corp" (from sessions/test.md)\n'
            "- [x] Question about Acme?\n"
            "**Conflict type**: principled\n"
            "**Description**: Conflicting Series info.\n"
            "\n"
            "Series B, closed March 2026.\n"
        )
        rc = main(["ingest-answers", "--path", str(tmp_path)])
        assert rc == 0
        assert "Ingested 1" in capsys.readouterr().out
        assert list((raw / "answers").glob("*.md"))
        assert (wiki / "_pending_questions_archive.md").exists()

    @staticmethod
    def _write_mixed_corpus(tmp_path: Path) -> tuple[Path, Path]:
        # Issue athenaeum#1446 fixture: one malformed block (bad header, so it
        # trips both `_parse_block`'s "malformed header" noise and
        # `ingest_answers`'s rewrite-pass "Preserving malformed" noise) plus
        # one well-formed answered block, so a run produces both noise AND a
        # real summary line to check for. Built in `tmp_path` — never the
        # live corpus.
        wiki = tmp_path / "wiki"
        raw = tmp_path / "raw"
        wiki.mkdir()
        raw.mkdir()
        # Issue athenaeum#1804: the answered block's source ref must resolve
        # so it archives (count-1) rather than being held — this fixture is
        # about the malformed-block noise, not the hold path.
        (raw / "sessions").mkdir()
        (raw / "sessions" / "test.md").write_text("Acme Corp notes.\n", encoding="utf-8")
        answered = (
            '## [2026-04-20] Entity: "Acme Corp" (from sessions/test.md)\n'
            "- [x] Question about Acme?\n"
            "**Conflict type**: principled\n"
            "**Description**: Conflicting Series info.\n"
            "\n"
            "Series B, closed March 2026.\n"
        )
        malformed = "## Not a real header\n" "- [x] garbled\n" "**Conflict type**: ???\n"
        (wiki / "_pending_questions.md").write_text(
            "# Pending Questions\n\n" + answered + "\n---\n\n" + malformed
        )
        return wiki, raw

    def test_quiet_flag_suppresses_malformed_noise(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # AC2 counter-example: `--quiet` against a fixture with a malformed
        # block and a valid answered block still prints the summary line but
        # neither of the per-block noise strings.
        #
        # Two distinct emitters carry the noise: `_parse_block`'s bare
        # `print(..., file=sys.stderr)` (checked via `capsys`, which captures
        # real stream writes) and the `log.warning` calls (checked via
        # `caplog`, since pytest installs its own log-capture handler that
        # pre-empts `logging.lastResort` — the handler real terminal usage
        # relies on to print an unconfigured logger's WARNING+ records to
        # stderr; `cmd_ingest_answers` never calls `configure_logging`).
        # Confirmed against the real `athenaeum` console script in a
        # subprocess: both noise lines appear on stderr unflagged and both
        # disappear under `--quiet`.
        import logging

        import athenaeum.answers as answers_module

        # Issue athenaeum#2516: `_write_mixed_corpus`'s malformed block text
        # is byte-identical across this test and the two siblings below (and
        # across two tests in test_answers.py) — reset the process-global
        # warn-once dedupe set so an earlier test's encounter can't mask
        # this one's own first-encounter assertions.
        monkeypatch.setattr(answers_module, "_MALFORMED_BLOCK_WARNED", set())

        caplog.set_level(logging.WARNING, logger="athenaeum.answers")
        self._write_mixed_corpus(tmp_path)
        rc = main(["ingest-answers", "--path", str(tmp_path), "--quiet"])
        assert rc == 0
        captured = capsys.readouterr()
        assert "Ingested 1 answered question(s)." in captured.out
        assert "malformed header" not in captured.out
        assert "malformed header" not in captured.err
        assert "Preserving malformed" not in captured.out
        assert "Preserving malformed" not in captured.err
        messages = [r.getMessage() for r in caplog.records]
        assert not any("malformed header" in m for m in messages)
        assert not any("Preserving malformed" in m for m in messages)

    def test_quiet_short_flag_also_suppresses_noise(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import logging

        import athenaeum.answers as answers_module

        monkeypatch.setattr(answers_module, "_MALFORMED_BLOCK_WARNED", set())

        caplog.set_level(logging.WARNING, logger="athenaeum.answers")
        self._write_mixed_corpus(tmp_path)
        rc = main(["ingest-answers", "--path", str(tmp_path), "-q"])
        assert rc == 0
        captured = capsys.readouterr()
        assert "Ingested 1 answered question(s)." in captured.out
        assert "malformed header" not in captured.err
        assert "Preserving malformed" not in captured.err
        messages = [r.getMessage() for r in caplog.records]
        assert not any("Preserving malformed" in m for m in messages)

    def test_without_quiet_flag_output_is_unchanged(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # AC3 positive control: the SAME fixture without `--quiet` still
        # emits both noise strings — proving the flag is additive, not a
        # default-behavior change. See the sibling quiet test's docstring
        # for why "Preserving malformed" (log-only, no paired print) is
        # asserted via `caplog` rather than `capsys`.
        import logging

        import athenaeum.answers as answers_module

        # Same byte-identical malformed-block content as the two sibling
        # tests above — reset so THIS test's own first encounter (the AC3
        # positive control: the print must still fire) is what gets
        # asserted (issue athenaeum#2516).
        monkeypatch.setattr(answers_module, "_MALFORMED_BLOCK_WARNED", set())

        caplog.set_level(logging.WARNING, logger="athenaeum.answers")
        self._write_mixed_corpus(tmp_path)
        rc = main(["ingest-answers", "--path", str(tmp_path)])
        assert rc == 0
        captured = capsys.readouterr()
        assert "Ingested 1 answered question(s)." in captured.out
        assert "malformed header" in captured.err
        messages = [r.getMessage() for r in caplog.records]
        assert any("Preserving malformed" in m for m in messages)

    def test_help_documents_quiet_flag(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # AC4: `ingest-answers --help` documents the new flag.
        with pytest.raises(SystemExit) as excinfo:
            main(["ingest-answers", "--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "--quiet" in out
        assert "-q" in out

    def test_second_summary_line_reports_held_and_no_writeback_counts(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Issue athenaeum#1804: a second summary line separates source files
        written, held blocks, and blocks archived with no write-back, by
        class — printed AFTER the unchanged `Ingested N ...` line.

        Issue athenaeum#1850: the same line now also reports ratified
        field-correction applies/rejects, and the old "were not applied ...
        re-submit" sentence is gone (a field-correction answer now IS
        applied/rejected, never a permanent no-write-back class)."""
        import json

        from athenaeum.corrections import (
            compute_correction_id,
            render_correction_id_marker,
        )

        wiki = tmp_path / "wiki"
        raw = tmp_path / "raw"
        wiki.mkdir()
        raw.mkdir()
        held = (
            '## [2026-04-20] Entity: "Held Co" (from sessions/never-resolves.md)\n'
            "- [x] Question about Held Co?\n"
            "**Conflict type**: principled\n"
            "**Description**: Conflicting info.\n"
            "\nNon-empty answer.\n"
        )
        amendment = (
            '## [2026-04-20] Entity: "Schema Co" (from raw/corrections/batch2.jsonl)\n'
            "- [x] Ratify the proposed schema amendment?\n"
            "**Conflict type**: schema-amendment\n"
            "**Description**: Proposed a new `founded_quarter` field.\n"
            "\nratify\n"
        )
        # Well-formed (parses, matches its own Correction ID) so the
        # ratified-apply path reaches the answer-token dispatch — answered
        # "reject", which needs no page/allowlist config to resolve.
        target = {"uid": "person-a"}
        cid = compute_correction_id(
            schema_version=1,
            target=target,
            op="set",
            field_name="current_title",
            value="VP Engineering",
        )
        correction = (
            '## [2026-04-20] Entity: "Correction Co" (from raw/corrections/batch.jsonl)\n'
            "- [x] Reject the proposed field correction?\n"
            "**Conflict type**: field-correction\n"
            f"**Description**: Target: {json.dumps(target, sort_keys=True)}\n"
            "Field: current_title\n"
            "Op: set\n"
            "Value: 'VP Engineering'\n"
            "Source: api:enrichment-vendor\n"
            "Reason: equal rank, undated\n"
            f"{render_correction_id_marker(cid)}\n"
            "\nreject\n"
        )
        (wiki / "_pending_questions.md").write_text(
            "# Pending Questions\n\n"
            + held
            + "\n---\n\n"
            + amendment
            + "\n---\n\n"
            + correction
        )

        rc = main(["ingest-answers", "--path", str(tmp_path)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "Ingested 2 answered question(s)." in out
        assert "1 held" in out
        assert "1 archived without write-back" in out
        assert "schema-amendment: 1" in out
        assert "not applied" not in out
        assert "0 correction(s) applied, 1 rejected" in out


class TestIngestMerges:
    """`athenaeum ingest-merges` subcommand (issue athenaeum#299).

    ``ingest_resolved_merges`` existed in ``pending_merges.py`` with zero
    callers and zero test coverage — nothing ever archived a resolved merge
    block, which is why ``_pending_merges.md`` grew unbounded in production
    (5MB/67K lines, 15 of 40 blocks already decided). This wires it up.
    """

    def test_missing_knowledge_dir_returns_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = main(["ingest-merges", "--path", str(tmp_path / "nope")])
        assert rc == 1
        assert "Knowledge directory not found" in capsys.readouterr().err

    def test_noop_on_empty_pending_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "wiki").mkdir()
        rc = main(["ingest-merges", "--path", str(tmp_path)])
        assert rc == 0
        assert "Archived 0" in capsys.readouterr().out

    def test_archives_resolved_block(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "_pending_merges.md").write_text(
            "# Pending Merges\n\n"
            '## [2026-05-29] Merge: "acme-corp"\n'
            "- [x] Approve this merge? Sources: a.md, b.md\n\n"
            "**Rationale**: dup pages\n"
            "**Sources**:\n- a.md\n- b.md\n"
            "**Confidence**: 0.90\n"
            "**Draft**:\n```markdown\nMerged body.\n```\n\n"
            "**Decision**: approve\n"
        )
        rc = main(["ingest-merges", "--path", str(tmp_path)])
        assert rc == 0
        assert "Archived 1" in capsys.readouterr().out
        archive = wiki / "_pending_merges_archive.md"
        assert archive.exists()
        assert "acme-corp" in archive.read_text(encoding="utf-8")
        # Resolved block no longer sits in the live/primary file.
        assert "acme-corp" not in (wiki / "_pending_merges.md").read_text(
            encoding="utf-8"
        )

    def test_leaves_unresolved_block_in_place(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "_pending_merges.md").write_text(
            "# Pending Merges\n\n"
            '## [2026-06-01] Merge: "still-open"\n'
            "- [ ] Approve this merge? Sources: c.md, d.md\n\n"
            "**Rationale**: dup pages\n"
            "**Sources**:\n- c.md\n- d.md\n"
            "**Confidence**: 0.80\n"
            "**Draft**:\n```markdown\nDraft body.\n```\n"
        )
        rc = main(["ingest-merges", "--path", str(tmp_path)])
        assert rc == 0
        assert "Archived 0" in capsys.readouterr().out
        assert "still-open" in (wiki / "_pending_merges.md").read_text(encoding="utf-8")
        assert not (wiki / "_pending_merges_archive.md").exists()


class TestRunRemovedConfigKeys:
    """athenaeum#2686: `run` prints a stderr notice for a removed key still set."""

    def test_removed_key_prints_stderr_notice(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import athenaeum.librarian as librarian_mod
        from athenaeum import config as config_mod

        monkeypatch.setattr(librarian_mod, "run", lambda **kw: 0)
        # No ignored-only removed key is left in the table since 0.36.0, so
        # the test registers a stand-in one.
        monkeypatch.setitem(
            config_mod._REMOVED_CONFIG_KEYS,
            "librarian.example_removed_key",
            "removed for this test; no longer read",
        )
        (tmp_path / "athenaeum.yaml").write_text("librarian:\n  example_removed_key: true\n")
        rc = main(["run", "--knowledge-root", str(tmp_path), "--dry-run"])
        assert rc == 0
        err = capsys.readouterr().err
        assert "WARNING:" in err
        assert "librarian.example_removed_key" in err
        assert "no longer read" in err

    def test_no_removed_key_prints_nothing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import athenaeum.librarian as librarian_mod

        monkeypatch.setattr(librarian_mod, "run", lambda **kw: 0)
        rc = main(["run", "--knowledge-root", str(tmp_path), "--dry-run"])
        assert rc == 0
        assert "removed" not in capsys.readouterr().err


class TestRunMaxApiCallsFlag:
    """Issue athenaeum#220 fix round — CLI coverage for --max-api-calls."""

    def test_default_passes_none_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`athenaeum run` without --max-api-calls hands None to librarian.run,
        leaving env/yaml/default precedence to the library."""
        import athenaeum.librarian as librarian_mod

        captured: dict[str, object] = {}

        def fake_run(**kwargs):
            captured.update(kwargs)
            return 0

        monkeypatch.setattr(librarian_mod, "run", fake_run)
        rc = main(["run", "--knowledge-root", str(tmp_path), "--dry-run"])
        assert rc == 0
        assert "max_api_calls" in captured
        assert captured["max_api_calls"] is None

    def test_explicit_flag_passes_value_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.librarian as librarian_mod

        captured: dict[str, object] = {}

        def fake_run(**kwargs):
            captured.update(kwargs)
            return 0

        monkeypatch.setattr(librarian_mod, "run", fake_run)
        rc = main(
            [
                "run",
                "--knowledge-root",
                str(tmp_path),
                "--dry-run",
                "--max-api-calls",
                "42",
            ]
        )
        assert rc == 0
        assert captured["max_api_calls"] == 42

    @pytest.mark.parametrize("bad", ["0", "-3", "banana"])
    def test_rejects_zero_negative_and_garbage(
        self, bad: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Zero/negative/non-numeric --max-api-calls is an argparse error (exit 2)."""
        with pytest.raises(SystemExit) as excinfo:
            main(["run", "--max-api-calls", bad])
        assert excinfo.value.code == 2
        assert "--max-api-calls" in capsys.readouterr().err


def _capture_librarian_run(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Replace librarian.run with a kwargs-capturing stub returning 0."""
    import athenaeum.librarian as librarian_mod

    captured: dict[str, object] = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(librarian_mod, "run", fake_run)
    return captured


class TestRunPathAlias:
    """Issue athenaeum#227 — `run --path` aliases `--knowledge-root`."""

    def test_path_alias_sets_knowledge_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = _capture_librarian_run(monkeypatch)
        rc = main(["run", "--path", str(tmp_path), "--dry-run"])
        assert rc == 0
        assert captured["knowledge_root"] == tmp_path

    def test_knowledge_root_still_accepted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = _capture_librarian_run(monkeypatch)
        rc = main(["run", "--knowledge-root", str(tmp_path), "--dry-run"])
        assert rc == 0
        assert captured["knowledge_root"] == tmp_path

    def test_help_mentions_both_spellings(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["run", "--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "--knowledge-root" in out
        assert "--path" in out


class TestRunStrictBudgetFlag:
    """Issue athenaeum#227 — `run --strict-budget` plumbs through to librarian.run."""

    def test_default_is_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = _capture_librarian_run(monkeypatch)
        rc = main(["run", "--knowledge-root", str(tmp_path), "--dry-run"])
        assert rc == 0
        assert captured["strict_budget"] is False

    def test_flag_passes_true(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = _capture_librarian_run(monkeypatch)
        rc = main(
            ["run", "--knowledge-root", str(tmp_path), "--dry-run", "--strict-budget"]
        )
        assert rc == 0
        assert captured["strict_budget"] is True


class TestRunAllowDegradedFlag:
    """Issue athenaeum#1135 — `run --allow-degraded` plumbs through to librarian.run."""

    def test_default_is_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = _capture_librarian_run(monkeypatch)
        rc = main(["run", "--knowledge-root", str(tmp_path), "--dry-run"])
        assert rc == 0
        assert captured["allow_degraded"] is False

    def test_flag_passes_true(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = _capture_librarian_run(monkeypatch)
        rc = main(
            ["run", "--knowledge-root", str(tmp_path), "--dry-run", "--allow-degraded"]
        )
        assert rc == 0
        assert captured["allow_degraded"] is True

    def test_help_documents_the_exit_code(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["run", "--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "--allow-degraded" in out
        assert "3" in out


class TestRunTypeFlag:
    """Issue athenaeum#1136 — `run --run-type` plumbs through to librarian.run,
    so a scheduled nightly can declare itself for spend-ledger attribution."""

    def test_default_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # None, not "librarian" -- the CLI leaves the default RESOLUTION
        # (env > "librarian") to librarian.run() itself (librarian_run_type).
        captured = _capture_librarian_run(monkeypatch)
        rc = main(["run", "--knowledge-root", str(tmp_path), "--dry-run"])
        assert rc == 0
        assert captured["run_type"] is None

    def test_flag_passes_the_value_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = _capture_librarian_run(monkeypatch)
        rc = main(
            [
                "run",
                "--knowledge-root",
                str(tmp_path),
                "--dry-run",
                "--run-type",
                "librarian-nightly",
            ]
        )
        assert rc == 0
        assert captured["run_type"] == "librarian-nightly"

    def test_help_documents_the_flag(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["run", "--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "--run-type" in out
        assert "ATHENAEUM_RUN_TYPE" in out


def _claims_knowledge(tmp_path: Path) -> Path:
    """Knowledge dir with the SAME claim restated across two distinct entities."""
    knowledge = tmp_path / "knowledge"
    wiki = knowledge / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "aaaa1111-profile.md").write_text(
        "---\nuid: aaaa1111\ntype: auto-memory\nname: profile\n"
        "sources:\n  - session: s1\n"
        '    claim: "Kromatic is Tristan\'s primary venture"\n'
        "---\nBody.\n"
    )
    (wiki / "bbbb2222-career.md").write_text(
        "---\nuid: bbbb2222\ntype: auto-memory\nname: career\n"
        "sources:\n  - session: s2\n"
        '    claim: "Tristan\'s primary venture is Kromatic"\n'
        "---\nBody.\n"
    )
    return knowledge


def _deterministic_embed(texts: list[str]) -> list[list[float]]:
    """Offline embedder: the two venture restatements share a vector."""
    venture = {
        "Kromatic is Tristan's primary venture",
        "Tristan's primary venture is Kromatic",
    }
    out: list[list[float]] = []
    for i, t in enumerate(texts):
        out.append([1.0, 0.0] if t.strip() in venture else [0.0, float(i + 1)])
    return out


class TestClaims:
    """`athenaeum claims --find` — cross-entity recurring-claim detector
    (issue athenaeum#272, slice 1 of athenaeum#258). READ-ONLY YAML report over the wiki."""

    def test_find_groups_cross_entity_restatement(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import yaml

        # Inject a deterministic offline embedder so the run never touches
        # chromadb / MiniLM (C7). The handler imports embed_texts at call
        # time, so patching the module attribute is sufficient.
        monkeypatch.setattr("athenaeum.search.embed_texts", _deterministic_embed)
        knowledge = _claims_knowledge(tmp_path)

        rc = main(["claims", "--find", "--path", str(knowledge)])
        assert rc == 0
        parsed = yaml.safe_load(capsys.readouterr().out)
        assert parsed["summary"]["threshold"] == 0.85
        assert parsed["summary"]["recurring_claim_count"] == 1
        assert parsed["summary"]["entities_scanned"] == 2
        assert parsed["recurring_claims"][0]["entity_count"] == 2

    def test_threshold_override_is_plumbed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import yaml

        monkeypatch.setattr("athenaeum.search.embed_texts", _deterministic_embed)
        knowledge = _claims_knowledge(tmp_path)

        rc = main(["claims", "--find", "--path", str(knowledge), "--threshold", "0.99"])
        assert rc == 0
        parsed = yaml.safe_load(capsys.readouterr().out)
        # Override reaches the report summary ...
        assert parsed["summary"]["threshold"] == 0.99
        # ... and is the active cutoff: the identical-vector pair (cosine 1.0)
        # still clears 0.99, so the group survives.
        assert parsed["summary"]["recurring_claim_count"] == 1

    def test_missing_wiki_returns_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = main(["claims", "--find", "--path", str(tmp_path / "nope")])
        assert rc == 1
        assert "Wiki root not found" in capsys.readouterr().err

    def test_without_find_prints_usage(
        self, knowledge_with_wiki: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = main(["claims", "--path", str(knowledge_with_wiki)])
        assert rc == 2
        assert "usage: athenaeum claims --find" in capsys.readouterr().err


class TestRunPushFlag:
    """Issue athenaeum#284: ``athenaeum run --push`` must propagate to ``librarian.run``
    as ``push_after_run=True``, and absence of the flag must leave the value
    at ``None`` (which the resolver then defaults to off)."""

    def test_push_flag_sets_push_after_run_true(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import librarian

        captured: dict[str, object] = {}

        def fake_run(**kwargs: object) -> int:
            captured.update(kwargs)
            return 0

        monkeypatch.setattr(librarian, "run", fake_run)
        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)
        rc = main(["run", "--path", str(knowledge), "--push", "--dry-run"])
        assert rc == 0
        assert captured.get("push_after_run") is True

    def test_no_push_flag_passes_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import librarian

        captured: dict[str, object] = {}

        def fake_run(**kwargs: object) -> int:
            captured.update(kwargs)
            return 0

        monkeypatch.setattr(librarian, "run", fake_run)
        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)
        rc = main(["run", "--path", str(knowledge), "--dry-run"])
        assert rc == 0
        # None lets the resolver default to off — explicit False would
        # collapse a future "yaml-on, no flag" precedence.
        assert captured.get("push_after_run") is None


class TestAsOfView:
    """Issue athenaeum#308 slice 3: the ``--as-of DATE`` temporal recall view.

    A read-only rewind through the upper bound: a claim valid THEN but expired
    NOW is returned. The live index is never overwritten.
    """

    @pytest.fixture
    def temporal_knowledge(self, tmp_path: Path) -> Path:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "closed.md").write_text(
            "---\nname: Closed Policy\ntype: reference\n"
            "description: rollout policy\nvalid_until: 2026-03-01\n---\n\nBody.\n",
            encoding="utf-8",
        )
        (wiki / "mid.md").write_text(
            "---\nname: Mid Policy\ntype: reference\n"
            "description: rollout policy\nvalid_until: 2026-06-01\n---\n\nBody.\n",
            encoding="utf-8",
        )
        (wiki / "always.md").write_text(
            "---\nname: Always Policy\ntype: reference\n"
            "description: rollout policy\n---\n\nBody.\n",
            encoding="utf-8",
        )
        return knowledge

    def test_recall_as_of_rewind(
        self,
        temporal_knowledge: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cache = tmp_path / "cache"
        rc = main(
            [
                "recall",
                "rollout",
                "--path",
                str(temporal_knowledge),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
                "--as-of",
                "2026-04-01",
                "--top-k",
                "10",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "mid.md" in out  # still valid on 2026-04-01
        assert "always.md" in out
        assert "closed.md" not in out  # expired by 2026-04-01
        # The as-of index lives in a scratch subdir, NOT the live index.
        assert (cache / "_asof" / "2026-04-01" / "wiki-index.db").exists()
        assert not (cache / "wiki-index.db").exists()

    def test_recall_bad_as_of_date_is_rejected(
        self, temporal_knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            main(
                [
                    "recall",
                    "rollout",
                    "--path",
                    str(temporal_knowledge),
                    "--as-of",
                    "not-a-date",
                ]
            )
        assert "invalid ISO date" in capsys.readouterr().err

    def test_reindex_as_of_note(
        self,
        temporal_knowledge: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cache = tmp_path / "asof-cache"
        rc = main(
            [
                "reindex",
                "--path",
                str(temporal_knowledge),
                "--cache-dir",
                str(cache),
                "--backend",
                "fts5",
                "--as-of",
                "2026-04-01",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        # mid + always are live on 2026-04-01; closed has expired. An as-of
        # build is always full (issue athenaeum#348 reconciliation).
        assert "FTS5 index rebuilt as of 2026-04-01 (full): 2 pages" in out


class TestEverySubparserHasFuncDefault:
    """Guard the athenaeum#553 dispatch invariant: every subcommand binds a ``func``.

    ``main()`` dispatches with a single ``return args.func(args)`` and no
    per-command branching. A subparser registered without a
    ``set_defaults(func=...)`` (directly, or inherited from an ancestor
    parser at parse time) would leave ``args.func`` unbound and the command
    would fall through / raise at dispatch — the exact "someone forgot to add
    the branch" failure this replaces. This walks the assembled parser tree
    and asserts every terminal command path resolves a callable ``func``.
    """

    @staticmethod
    def _subparsers_action(
        parser: argparse.ArgumentParser,
    ) -> argparse._SubParsersAction | None:
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                return action
        return None

    def _terminal_paths(
        self,
        parser: argparse.ArgumentParser,
        prefix: list[str],
        inherited_func: bool,
    ):
        """Yield ``(path, has_resolvable_func)`` for every leaf command path.

        ``has_resolvable_func`` is ``True`` when the leaf subparser — or any
        ancestor on its path — binds a ``func`` default, mirroring argparse's
        parse-time default inheritance (a nested command like ``dedupe
        persons`` inherits ``func`` from its ``dedupe`` parent).
        """
        action = self._subparsers_action(parser)
        has_func = inherited_func or (parser.get_default("func") is not None)
        if action is None:
            yield prefix, has_func
            return
        for name, subparser in action.choices.items():
            yield from self._terminal_paths(subparser, [*prefix, name], has_func)

    def test_every_registered_subparser_has_func_default(self) -> None:
        parser = build_parser()
        top = self._subparsers_action(parser)
        assert top is not None, "top-level parser registered no subcommands"

        missing = [
            " ".join(path)
            for path, has_func in self._terminal_paths(
                parser, prefix=[], inherited_func=False
            )
            if not has_func
        ]
        assert not missing, (
            "these subcommand paths dispatch via `args.func` but bind no "
            f"`func` default (add set_defaults(func=...)): {missing}"
        )

    def test_guard_detects_a_stripped_binding(self) -> None:
        """The guard must actually fail when a real binding is removed."""
        parser = build_parser()
        top = self._subparsers_action(parser)
        assert top is not None
        # Strip the func from a top-level leaf command and confirm the walk
        # now flags at least one unresolved path — proves the assertion above
        # is not vacuously green.
        victim = next(
            sp
            for sp in top.choices.values()
            if self._subparsers_action(sp) is None
            and sp.get_default("func") is not None
        )
        victim.set_defaults(func=None)
        missing = [
            path
            for path, has_func in self._terminal_paths(
                parser, prefix=[], inherited_func=False
            )
            if not has_func
        ]
        assert missing, "guard failed to detect a stripped func binding"


class TestEverySubparserHelpRenders:
    """Guard athenaeum#1004: an unescaped literal ``%`` in a ``help=`` string
    makes argparse's ``_expand_help`` crash at *render* time (``%(...)s``
    interpolation runs the whole help string through ``% params``), not at
    parser-build time — so only actually calling ``--help`` catches it. This
    walks every registered subparser, top-level and nested, and calls
    ``format_help()`` on each, so the whole class of unescaped-``%`` help
    crashes fails CI, not the operator's terminal.
    """

    @staticmethod
    def _all_parsers(parser: argparse.ArgumentParser, prefix: list[str]):
        yield prefix, parser
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, subparser in action.choices.items():
                    yield from TestEverySubparserHelpRenders._all_parsers(
                        subparser, [*prefix, name]
                    )

    def test_format_help_does_not_crash_for_any_subparser(self) -> None:
        parser = build_parser()
        failures: list[tuple[str, str]] = []
        for path, sub in self._all_parsers(parser, prefix=[]):
            try:
                sub.format_help()
            except Exception as exc:  # noqa: BLE001 - failure detail matters
                failures.append((" ".join(path) or "athenaeum", repr(exc)))
        assert not failures, (
            "these subcommand paths crash rendering --help (likely an "
            f"unescaped literal % in a help= string — use %%): {failures}"
        )

    def test_memory_class_backfill_help_exits_zero(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Regression test for the reported crash: ``athenaeum memory-class
        backfill --help`` used to raise ``TypeError: %o format: an integer
        is required, not dict`` from the ``~97%`` in ``--classifier``'s help.
        """
        with pytest.raises(SystemExit) as excinfo:
            main(["memory-class", "backfill", "--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "97%" in out


class TestSubcommandLoaderRegistryStaysInSync:
    """Guard athenaeum#1360 residual: ``main()``'s lazy dispatch registry
    (``cli._SUBCOMMAND_LOADERS``) must name every subcommand ``build_parser()``
    actually registers, aliases included — a subcommand added to a ``_cmd_*``
    module without a matching registry entry would silently fall back to the
    slow (but still correct) eager path in ``main()``, which is safe but would
    make the fast path quietly stop covering new commands with nobody
    noticing. This walks the real, eagerly-built top-level parser and diffs
    its subcommand name set against the registry's keys.
    """

    def test_registry_key_set_matches_top_level_choices(self) -> None:
        from athenaeum.cli import _SUBCOMMAND_LOADERS

        parser = build_parser()
        top = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        actual = set(top.choices)
        registered = set(_SUBCOMMAND_LOADERS)
        missing, extra = actual - registered, registered - actual
        assert not missing and not extra, (
            "cli._SUBCOMMAND_LOADERS is out of sync with build_parser()'s "
            f"top-level subcommands.\n  missing from registry: {sorted(missing)}\n"
            f"  registry entries with no matching subcommand: {sorted(extra)}"
        )

    def test_each_registry_entry_resolves_and_dispatches_lazily(self) -> None:
        """Every registry entry must actually import cleanly and produce a
        parser whose subcommand matches what the eager build produced —
        proving the fast path is not just present but functionally identical.
        """
        from athenaeum.cli import _build_lazy_parser

        parser = build_parser()
        top = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        for name in top.choices:
            lazy_parser = _build_lazy_parser(name)
            lazy_top = next(
                action
                for action in lazy_parser._actions
                if isinstance(action, argparse._SubParsersAction)
            )
            assert name in lazy_top.choices, (
                f"_build_lazy_parser({name!r}) did not register {name!r}"
            )


class TestHelpFlagOrderingMatchesEagerParser:
    """Regression for a review-caught bug: a help flag *before* the
    subcommand token must still render the FULL top-level subcommand
    listing, not whatever single group the lazy path happens to import.

    ``athenaeum -h recall`` used to build a lazy parser scoped to
    ``recall``'s owning module (5 names) and print *that* parser's
    ``-h`` output, silently hiding every other subcommand. ``-h``/
    ``--help`` *after* the subcommand token is unaffected -- it belongs
    to that subcommand's own subparser either way, which the lazy path
    builds identically to the eager one (covered by
    ``TestEverySubparserHelpRenders.test_memory_class_backfill_help_exits_zero``).
    """

    @staticmethod
    def _full_subcommand_names() -> set[str]:
        parser = build_parser()
        top = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        return set(top.choices)

    @pytest.mark.parametrize("help_flag", ["-h", "--help"])
    def test_help_before_subcommand_lists_every_subcommand(
        self, help_flag: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main([help_flag, "recall"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        missing = [name for name in self._full_subcommand_names() if name not in out]
        assert not missing, (
            f"`athenaeum {help_flag} recall` did not list every subcommand "
            f"-- missing: {sorted(missing)}"
        )

    def test_help_before_version_still_shows_full_help(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``-h`` ahead of ``--version`` must win with the full listing, not
        the minimal ``--version``-only parser the fast path would build.
        """
        with pytest.raises(SystemExit) as excinfo:
            main(["-h", "--version"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        missing = [name for name in self._full_subcommand_names() if name not in out]
        assert not missing, (
            f"`athenaeum -h --version` did not list every subcommand -- "
            f"missing: {sorted(missing)}"
        )

    def test_help_after_subcommand_still_scopes_to_that_subcommand(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Sanity check that the fix didn't overcorrect: ``<cmd> --help``
        (subcommand-first) must still show that subcommand's own help, not
        the full top-level listing.
        """
        with pytest.raises(SystemExit) as excinfo:
            main(["recall", "--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "usage: athenaeum recall" in out
        # Only recall's own group siblings may legitimately appear (e.g. as
        # substrings of its own help text); unrelated top-level commands
        # from other groups must not.
        assert "memory-class" not in out
        assert "push-metrics" not in out


class TestCorrectionsTrustDryrun:
    """``athenaeum corrections-trust-dryrun`` (issue athenaeum#2331, TG3) —
    end-to-end smoke test through real argv parsing + dispatch, on top of
    the thorough unit coverage in
    ``test_corrections.py::TestTrustDryRunReport``."""

    def test_empty_store_reports_zero_edges_zero_flips(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "wiki").mkdir()
        rc = main(["corrections-trust-dryrun", "--path", str(tmp_path)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "0 trust edges configured" in out
        assert "0 verdicts would change" in out

    def test_json_flag_emits_valid_json(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "wiki").mkdir()
        rc = main(["corrections-trust-dryrun", "--path", str(tmp_path), "--json"])
        assert rc == 0
        import json

        payload = json.loads(capsys.readouterr().out)
        assert payload == {
            "edges": [],
            "has_evidence_kind_scoped_edge": False,
            "flips": [],
        }

    def test_text_rendering_with_edges_and_a_flip(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A real athenaeum.yaml (not a hand-built config dict) with two
        edges -- one that matches and flips a verdict, one that names an
        `evidence_kind` and can never fire at this seam -- to exercise the
        text renderer's edge-listing, flip-listing and evidence-kind-
        warning branches end-to-end through real argv dispatch."""
        import yaml

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "p.md").write_text(
            "---\n"
            "uid: person-a\n"
            "type: person\n"
            "name: A\n"
            "revenue: 100\n"
            "source: user:self-report\n"
            "---\n\n# A\n"
        )
        raw = tmp_path / "raw" / "govdb-feed"
        raw.mkdir(parents=True)
        envelope = {
            "record": "batch",
            "schema_version": 1,
            "submitter": "govdb-feed",
            "batch_id": "20260806T030000Z-1a2b3c4d",
            "created_at": "2026-08-06T03:00:00Z",
            "defaults": {
                "op": "set",
                "field": "revenue",
                "source": "api:govdb",
                "observed_at": "2026-08-06T00:00:00Z",
            },
        }
        record = {"record": "correction", "target": {"uid": "person-a"}, "value": "500"}
        import json as json_mod

        (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text(
            json_mod.dumps(envelope) + "\n" + json_mod.dumps(record) + "\n"
        )
        (tmp_path / "athenaeum.yaml").write_text(
            yaml.safe_dump(
                {
                    "librarian": {
                        "corrections": {
                            "fields": {"revenue": {"shape": "scalar", "writers": ["govdb-feed"]}}
                        },
                        "source_trust_enabled": False,
                        "source_trust_edges": [
                            {
                                "domain": {"entity_type": "person", "field": "revenue"},
                                "over": "api:govdb",
                                "under": "user",
                            },
                            {
                                "domain": {
                                    "entity_type": "person",
                                    "field": "revenue",
                                    "evidence_kind": "document",
                                },
                                "over": "api:govdb",
                                "under": "user",
                            },
                        ],
                    }
                }
            )
        )
        rc = main(["corrections-trust-dryrun", "--path", str(tmp_path)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "NOTE: one or more configured edges name a `domain.evidence_kind`" in out
        assert "2 trust edge(s) configured:" in out
        assert "edge[0]:" in out and "edge[1]:" in out
        assert "1 verdict(s) would change:" in out
        assert "today:      deferred-lower-precedence" in out
        assert "if enabled: applied" in out


class TestRemovedSurfaces:
    """``athenaeum merges`` and ``athenaeum questions`` are gone (issue
    athenaeum#2457), as the athenaeum#1992 deprecation promised for 0.24.0.

    Both are removed outright, not aliased: a caller gets argparse's normal
    unknown-command error, and the replacement spelling under ``decisions``
    is asserted in the same test so a pass can never mean "the whole
    parser stopped registering anything".
    """

    REMOVED_INVOCATIONS = [
        ["merges", "list"],
        ["merges", "next"],
        ["merges", "count"],
        ["merges", "revalidate"],
        ["merges", "recompare"],
        ["merges", "scrub-pii"],
        ["merges", "propose-fold"],
        ["merges", "provenance"],
        ["questions", "list"],
        ["questions", "next"],
        ["questions", "count"],
    ]

    def _top_level_choices(self) -> set[str]:
        parser = build_parser()
        top = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        return set(top.choices)

    def test_neither_noun_is_registered(self) -> None:
        choices = self._top_level_choices()
        assert "merges" not in choices
        assert "questions" not in choices
        # Positive control: the replacement surface IS registered, so this
        # test cannot pass on an empty/broken parser.
        assert "decisions" in choices

    def test_not_in_the_lazy_dispatch_registry(self) -> None:
        from athenaeum.cli import _SUBCOMMAND_LOADERS

        assert "merges" not in _SUBCOMMAND_LOADERS
        assert "questions" not in _SUBCOMMAND_LOADERS
        assert "decisions" in _SUBCOMMAND_LOADERS

    @pytest.mark.parametrize("argv", REMOVED_INVOCATIONS, ids=lambda a: " ".join(a))
    def test_invoking_a_removed_command_is_an_unknown_command_error(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(argv) == 2
        err = capsys.readouterr().err
        assert f"`athenaeum {argv[0]}` was removed in 0.24.0" in err
        assert "use `athenaeum decisions ...`" in err
        assert "docs/guides/upgrading.md" in err
        assert "invalid choice" not in err

    @pytest.mark.parametrize(
        "verb",
        [
            "list",
            "next",
            "count",
            "revalidate",
            "recompare",
            "scrub-pii",
            "propose-fold",
            "provenance",
        ],
    )
    def test_the_decisions_replacement_verb_is_registered(self, verb: str) -> None:
        """Every removed ``merges`` verb has a live ``decisions`` spelling —
        the mapping ``docs/guides/upgrading.md`` publishes."""
        parser = build_parser()
        top = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        decisions = top.choices["decisions"]
        sub = next(
            action
            for action in decisions._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        assert verb in sub.choices

    def test_the_handler_module_is_deleted(self) -> None:
        import importlib.util

        assert importlib.util.find_spec("athenaeum._cmd_questions") is None

    def test_the_deprecated_cli_switch_is_gone(self) -> None:
        """The switch existed only to announce these two surfaces, so it goes
        with them: no resolver, no message tables, no removal-version
        constant."""
        import athenaeum.config as config

        for name in (
            "resolve_deprecated_cli_surfaces_enabled",
            "deprecated_cli_surface_message",
            "DEPRECATED_CLI_SURFACE_MESSAGES",
            "DEPRECATED_CLI_SURFACE_VERB_MESSAGES",
            "DEPRECATED_CLI_SURFACE_REMOVAL_VERSION",
        ):
            assert not hasattr(config, name), name


class TestSevenOneShotRepairCommandsRemoved:
    """Seven one-shot repair commands, each written around one now-fixed
    engine defect, are removed outright (issue athenaeum#2466): no deprecation
    period, no replacement — argparse's normal unknown-command/unknown-choice
    error is what a caller gets.

    ``storage`` and ``auto-memory`` are command GROUPS, not single verbs:
    ``auto-memory`` had no subcommand left once ``prune``/``prune-index``/
    ``prune-code-entities`` were all removed, so the whole noun is gone;
    ``storage`` keeps ``migrate-pii``/``lint-pii``/``lint-mapping`` and only
    loses its ``audit-h1-redaction``/``prune-dispositions`` sub-choices.

    ``split-oversize`` (issue athenaeum#2550) is folded into this class's
    registry/choices/module-deletion checks ONLY -- the class name stays
    "seven" because that count still describes
    ``REMOVED_TOP_LEVEL_INVOCATIONS``/``test_invoking_a_removed_top_level_
    command_is_an_unknown_choice_error``'s own plain-argparse-rejection
    coverage, which ``split-oversize`` deliberately does NOT share: issue
    athenaeum#2550 AC5 requires a removed subcommand invocation to name its
    replacement, so ``split-oversize`` gets a dedicated, non-argparse
    check in ``TestSplitOversizeRemovedWithReplacementMessage`` below
    instead of an eighth parametrize entry here.
    """

    #: (top-level argv, expected invalid-choice token). A top-level verb
    #: argparse rejects before ever reaching a sub-subparser.
    REMOVED_TOP_LEVEL_INVOCATIONS = [
        (["paste-cleanup"], "paste-cleanup"),
        (["dedup-oversize-escalations"], "dedup-oversize-escalations"),
        (["auto-memory", "prune"], "auto-memory"),
        (["auto-memory", "prune-index"], "auto-memory"),
        (["auto-memory", "prune-code-entities"], "auto-memory"),
    ]

    #: (``storage`` sub-argv, expected invalid-choice token) — ``storage``
    #: itself stays registered, so these are rejected one level down.
    REMOVED_STORAGE_SUB_INVOCATIONS = [
        (["storage", "audit-h1-redaction"], "audit-h1-redaction"),
        (["storage", "prune-dispositions"], "prune-dispositions"),
    ]

    def _top_level_choices(self) -> set[str]:
        parser = build_parser()
        top = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        return set(top.choices)

    def test_none_of_the_seven_is_a_top_level_choice(self) -> None:
        choices = self._top_level_choices()
        assert "paste-cleanup" not in choices
        assert "dedup-oversize-escalations" not in choices
        assert "auto-memory" not in choices
        assert "split-oversize" not in choices  # issue athenaeum#2550
        # Positive control: a sibling command registered by the SAME
        # grouping module (_cmd_curate) still is, so this cannot pass on an
        # empty/broken parser.
        assert "dedupe" in choices
        assert "claims" in choices

    def test_storage_keeps_its_live_subcommands_only(self) -> None:
        parser = build_parser()
        top = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        storage = top.choices["storage"]
        sub = next(
            action
            for action in storage._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        assert "audit-h1-redaction" not in sub.choices
        assert "prune-dispositions" not in sub.choices
        # Positive control: storage's other subcommands are untouched.
        assert "migrate-pii" in sub.choices
        assert "lint-pii" in sub.choices
        assert "lint-mapping" in sub.choices

    def test_not_in_the_lazy_dispatch_registry(self) -> None:
        from athenaeum.cli import _SUBCOMMAND_LOADERS

        assert "paste-cleanup" not in _SUBCOMMAND_LOADERS
        assert "dedup-oversize-escalations" not in _SUBCOMMAND_LOADERS
        assert "auto-memory" not in _SUBCOMMAND_LOADERS
        assert "split-oversize" not in _SUBCOMMAND_LOADERS  # issue athenaeum#2550
        assert "dedupe" in _SUBCOMMAND_LOADERS
        assert "storage" in _SUBCOMMAND_LOADERS

    @pytest.mark.parametrize(
        "argv,token",
        REMOVED_TOP_LEVEL_INVOCATIONS,
        ids=lambda v: v if isinstance(v, str) else " ".join(v),
    )
    def test_invoking_a_removed_top_level_command_is_an_unknown_choice_error(
        self, argv: list[str], token: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(argv) == 2
        err = capsys.readouterr().err
        assert " ".join(argv[:1]) in err
        assert "was removed in 0.24.0" in err
        assert "there is no replacement" in err
        assert "invalid choice" not in err

    @pytest.mark.parametrize(
        "argv,token",
        REMOVED_STORAGE_SUB_INVOCATIONS,
        ids=lambda v: v if isinstance(v, str) else " ".join(v),
    )
    def test_invoking_a_removed_storage_subcommand_is_an_unknown_choice_error(
        self, argv: list[str], token: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(argv) == 2
        err = capsys.readouterr().err
        assert f"`athenaeum {' '.join(argv)}` was removed in 0.24.0" in err
        assert "there is no replacement" in err
        assert "invalid choice" not in err

    def test_the_handler_modules_are_deleted(self) -> None:
        import importlib.util

        assert importlib.util.find_spec("athenaeum._cmd_paste_cleanup") is None
        assert importlib.util.find_spec("athenaeum.paste_cleanup") is None
        assert importlib.util.find_spec("athenaeum.filename_entity_prune") is None
        # issue athenaeum#2550
        assert importlib.util.find_spec("athenaeum._cmd_split_oversize") is None
        assert importlib.util.find_spec("athenaeum.oversize_split") is None

    def test_the_kept_sibling_commands_still_work(self) -> None:
        """``recover-parked``, ``quarantine requeue``, ``repair
        --contact-records``, ``pii-restore``, ``decisions migrate`` and
        ``recovery-yield`` are explicitly in scope to stay unchanged — assert
        each still parses (``--help`` never mutates anything and exits 0)."""
        for argv in (
            ["recover-parked", "--help"],
            ["quarantine", "requeue", "--help"],
            ["repair", "--help"],
            ["pii-restore", "--help"],
            ["decisions", "--help"],
            ["recovery-yield", "--help"],
        ):
            with pytest.raises(SystemExit) as excinfo:
                main(argv)
            assert excinfo.value.code == 0, " ".join(argv)


class TestSplitOversizeRemovedWithReplacementMessage:
    """Issue athenaeum#2550 AC5: unlike the seven one-shot repair commands
    above (bare argparse "invalid choice", no replacement named),
    invoking ``athenaeum split-oversize`` prints which command replaces
    it. ``main`` catches the name in its own pre-parse peek (the same
    mechanism the fast lazy-dispatch path already uses), BEFORE any
    parser -- lazy or eager -- is built, so ``split-oversize`` never goes
    back into any parser's ``choices`` just to carry this message. That
    also means ``main`` returns the exit code directly rather than
    raising ``SystemExit`` the way an argparse-rejected invocation does."""

    def test_prints_the_replacement_command_and_exits_2(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        exit_code = main(["split-oversize"])

        assert exit_code == 2
        err = capsys.readouterr().err
        assert "split-oversize" in err
        assert "athenaeum recompile" in err

    def test_fires_regardless_of_trailing_args(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The peek only looks at the first non-option token -- trailing
        flags/args (as a caller migrating a stale script might still
        pass) must not dodge the message or reach real argument
        parsing."""
        exit_code = main(["split-oversize", "--apply", "--uid", "aaaa1111"])

        assert exit_code == 2
        err = capsys.readouterr().err
        assert "athenaeum recompile" in err

    def test_does_not_register_a_removed_subparsers_module(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The replacement message fires before ``_build_lazy_parser`` or
        ``build_parser`` is ever called -- confirmed indirectly: the
        deleted ``_cmd_split_oversize`` module is never imported, so this
        cannot be exercising a resurrected subparser."""
        import sys as _sys

        assert "athenaeum._cmd_split_oversize" not in _sys.modules
        main(["split-oversize"])
        assert "athenaeum._cmd_split_oversize" not in _sys.modules


class TestRemovedCommandsPointToReplacements:
    """Every command 0.24.0 removed prints one line naming its replacement (or
    saying there is none), exits 2, and is absent from ``--help``."""

    WITH_REPLACEMENT = [
        (["merges", "list"], "use `athenaeum decisions ...`"),
        (["questions", "count"], "use `athenaeum decisions ...`"),
        (["rebuild-index"], "use `athenaeum reindex`"),
        (["split-oversize"], "use `athenaeum recompile`"),
    ]
    NO_REPLACEMENT = [
        ["paste-cleanup"],
        ["dedup-oversize-escalations"],
        ["auto-memory", "prune"],
        ["auto-memory", "prune-index"],
        ["auto-memory", "prune-code-entities"],
        ["storage", "prune-dispositions"],
        ["storage", "audit-h1-redaction"],
    ]

    @pytest.mark.parametrize(
        "argv,hint",
        WITH_REPLACEMENT,
        ids=lambda v: v if isinstance(v, str) else " ".join(v),
    )
    def test_replacement_is_named_on_stderr(
        self, argv: list[str], hint: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(argv) == 2
        captured = capsys.readouterr()
        assert hint in captured.err
        assert "docs/guides/upgrading.md" in captured.err
        assert captured.out == ""
        assert captured.err.count("\n") == 1  # one line, not a subcommand list

    @pytest.mark.parametrize("argv", NO_REPLACEMENT, ids=" ".join)
    def test_no_replacement_is_stated(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(argv) == 2
        err = capsys.readouterr().err
        assert "the defect it repaired is fixed, so there is no replacement" in err
        assert err.count("\n") == 1

    def test_none_of_them_appears_in_help(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        for name in (
            "merges",
            "questions",
            "rebuild-index",
            "split-oversize",
            "paste-cleanup",
            "dedup-oversize-escalations",
            "auto-memory",
        ):
            assert not re.search(rf"^ {{2}}{re.escape(name)}\s", out, re.MULTILINE), name
        # Positive controls: the live replacements are listed.
        assert "decisions" in out
        assert "reindex" in out

    def test_storage_help_hides_the_removed_sub_verbs(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["storage", "--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "prune-dispositions" not in out
        assert "audit-h1-redaction" not in out
        assert "migrate-pii" in out


class TestGroupedTopLevelHelp:
    """athenaeum#2686: `athenaeum --help` groups subcommands."""

    def test_every_subcommand_is_in_exactly_one_group(self) -> None:
        from athenaeum.cli import _COMMAND_GROUPS, _SUBCOMMAND_LOADERS

        grouped = [name for _, names in _COMMAND_GROUPS for name in names]
        duplicates = sorted({n for n in grouped if grouped.count(n) > 1})
        assert not duplicates, f"listed in more than one help group: {duplicates}"
        ungrouped = sorted(set(_SUBCOMMAND_LOADERS) - set(grouped))
        assert not ungrouped, (
            f"subcommands missing from _COMMAND_GROUPS in cli.py: {ungrouped}"
        )
        unknown = sorted(set(grouped) - set(_SUBCOMMAND_LOADERS))
        assert not unknown, f"groups name unregistered commands: {unknown}"

    def test_top_level_help_lists_groups_and_every_command(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum.cli import _COMMAND_GROUPS, _SUBCOMMAND_LOADERS

        with pytest.raises(SystemExit) as exc:
            main(["--help"])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        for heading, _ in _COMMAND_GROUPS:
            assert f"\n{heading}:\n" in out
        listed = {
            line.split()[0] for line in out.splitlines() if line.startswith("  ") and line.split()
        }
        assert set(_SUBCOMMAND_LOADERS) <= listed
        # No flat `{a,b,c,...}` choice list.
        assert "{init," not in out

    def test_grouping_does_not_change_parsing(self) -> None:
        from athenaeum.cli import build_parser

        parser = build_parser()
        assert parser.parse_args(["decisions", "count"]).command == "decisions"
        with pytest.raises(SystemExit):
            parser.parse_args(["not-a-command"])


