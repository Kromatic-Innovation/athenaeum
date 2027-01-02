# SPDX-License-Identifier: Apache-2.0
"""Tests for the Claude Code ``UserPromptSubmit`` adapter (issue athenaeum#1621).

One test class per acceptance criterion, mirroring ``tests/test_context_core.py``'s
own convention of naming the counter-example each test defeats.
"""

from __future__ import annotations

import ast
import contextlib
import errno
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import warnings
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.environ_support import changed_names, child_environ

_REPO = Path(__file__).resolve().parent.parent
SRC = str(_REPO / "src")
ADAPTER_PY = _REPO / "src" / "athenaeum" / "claude_code_adapter.py"

_BASE_ENV = {"PYTHONPATH": SRC, "PATH": "/usr/bin:/bin"}


@pytest.fixture(autouse=True)
def _hermetic_witness_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """In-process hook runs sign through ``athenaeum_witness``, which keeps its
    device key under the user config dir; point that at ``tmp_path``.

    The hook opens the configured knowledge root's store from its settings
    (athenaeum#3919), so the root is a fresh ``tmp_path`` one unless a test
    sets its own."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(tmp_path / "knowledge"))


def _build_index(
    path: Path,
    pages: int,
    *,
    extra_rows: list[tuple] | None = None,
) -> Path:
    """Minimal FTS5 fixture index, mirroring ``tests/test_context_core.py``'s
    ``_build_index`` (not imported from there — that module has no public
    fixture surface of its own; each test file builds its own tiny index).
    """
    ddl = (
        "CREATE VIRTUAL TABLE wiki USING fts5("
        "filename, name, tags, aliases, description, "
        "audience UNINDEXED, type UNINDEXED, memory_tier UNINDEXED, "
        'tokenize="porter unicode61")'
    )
    conn = sqlite3.connect(path)
    conn.execute(ddl)
    rows = []
    for i in range(pages):
        rows.append(
            (
                "filler-page-%d.md" % i,
                "Filler Page %d" % i,
                "filler",
                "",
                "filler description %d" % i,
                "|__access_open__|",
                "reference",
                "warm",
            )
        )
    if extra_rows:
        rows.extend(extra_rows)
    conn.executemany(
        "INSERT INTO wiki (filename, name, tags, aliases, description, "
        "audience, type, memory_tier) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()
    return path


def _run_adapter(
    stdin_json: str,
    *,
    cache_dir: Path,
    timeout: float = 30,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    env = dict(_BASE_ENV)
    env["ATHENAEUM_CACHE_DIR"] = str(cache_dir)
    # The witness hook mints a device key under the user config dir; keep a
    # child process from writing one into the real account (athenaeum#3307).
    env["XDG_CONFIG_HOME"] = str(cache_dir / "xdg-config")
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "athenaeum.claude_code_adapter"],
        input=stdin_json,
        capture_output=True,
        text=True,
        env=child_environ(env),
        timeout=timeout,
    )


@pytest.fixture()
def imported_adapter():
    """Import ``athenaeum.claude_code_adapter`` (and ``athenaeum.context``,
    for tests that monkeypatch its ``build_context_for_turn``) for
    in-process testing — factored out of the ``sys.path`` dance every
    in-process test in this file otherwise repeats individually (issue
    athenaeum#1661's new tests below are numerous enough that inlining it
    each time would be its own maintenance burden).
    """
    sys.path.insert(0, SRC)
    try:
        import athenaeum.claude_code_adapter as adapter
        import athenaeum.context as context_mod

        yield adapter, context_mod
    finally:
        sys.path.remove(SRC)


def _run_cli_context(
    stdin_json: str, *, cache_dir: Path, timeout: float = 30
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "athenaeum.cli",
            "context",
            "--stdin-json",
            "--cache-dir",
            str(cache_dir),
        ],
        input=stdin_json,
        capture_output=True,
        text=True,
        env=child_environ(_BASE_ENV),
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# AC1 — additionalContext equals the CLI's preamble + render.text
# ---------------------------------------------------------------------------


class TestAC1MatchesCliRender:
    """Counter-example this defeats: an adapter that re-renders from
    ``candidates[]`` with its own bullet format, drifting from the core's
    ``render.text`` the moment either implementation changes independently.

    Updated by issue athenaeum#1661: the adapter's ``additionalContext`` is no
    longer byte-identical to the CLI's bare ``render.text`` — it is now that
    text prefixed with ``render.preamble`` and a newline, matching the shell
    hook's own final ``printf`` (``user-prompt-recall.sh:1213``). This
    class's claim narrows from "equals `render.text`" to "equals
    `render.preamble` + `render.text`", still deriving both halves from the
    SAME CLI-produced envelope so the two implementations can't drift.
    """

    def test_additional_context_equals_cli_render_text(self, tmp_path: Path) -> None:
        # Two independently-built, identical fixture indexes under separate
        # cache dirs — NOT one shared cache dir — so the CLI call's
        # session-dedup bookkeeping can never suppress a candidate the
        # adapter call would otherwise also see (both are Tier-1 callers of
        # the same session-dedup mechanism; sharing a cache dir would make
        # whichever call runs second see fewer candidates than the first,
        # for a reason that has nothing to do with this equality claim).
        extra_row = (
            "gribwood-page.md",
            "Gribwood Widget",
            "gribwood",
            "",
            "the only gribwood page in this fixture",
            "|__access_open__|",
            "reference",
            "warm",
        )
        cache_a = tmp_path / "cache-a"
        cache_b = tmp_path / "cache-b"
        cache_a.mkdir()
        cache_b.mkdir()
        _build_index(cache_a / "wiki-index.db", 0, extra_rows=[extra_row])
        _build_index(cache_b / "wiki-index.db", 0, extra_rows=[extra_row])

        stdin_payload = json.dumps({"prompt": "gribwood widget", "session_id": "ac1-sess"})

        cli_result = _run_cli_context(stdin_payload, cache_dir=cache_a)
        assert cli_result.returncode == 0, cli_result.stderr
        cli_envelope = json.loads(cli_result.stdout)
        expected_text = cli_envelope["render"]["text"]
        expected_preamble = cli_envelope["render"]["preamble"]
        # Sanity: the fixture actually produced a hit, or this test would
        # pass vacuously on two empty strings.
        assert expected_text != "", "fixture produced no candidates — test is vacuous"

        adapter_result = _run_adapter(stdin_payload, cache_dir=cache_b)
        assert adapter_result.returncode == 0, adapter_result.stderr
        assert adapter_result.stderr == ""
        adapter_lines = [line for line in adapter_result.stdout.splitlines() if line.strip()]
        assert len(adapter_lines) == 1, f"expected one JSON line, got: {adapter_result.stdout!r}"
        hook_output = json.loads(adapter_lines[0])

        assert hook_output == {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": f"{expected_preamble}\n{expected_text}",
            }
        }


# ---------------------------------------------------------------------------
# AC2 — no SQL, no ranking, no budget arithmetic in the adapter's own source
# ---------------------------------------------------------------------------

_FORBIDDEN_IMPORT_MODULES = {
    "sqlite3",
    "athenaeum.search",
    "athenaeum.push_metrics",
    "athenaeum.provider",
}

# A real SQL statement shape, not a bare keyword — "from" and "where" are
# ordinary English words and would false-positive a naive substring check
# (the exact failure mode this issue warns against: "too weak" for a bare
# `SELECT` grep, but a bare-keyword grep would itself be "too broad").
_SQL_STATEMENT_RE = re.compile(
    r"\bSELECT\b.{0,200}?\bFROM\b|\bINSERT\s+INTO\b|\bDELETE\s+FROM\b|\bCREATE\s+(VIRTUAL\s+)?TABLE\b",
    re.IGNORECASE | re.DOTALL,
)

# Identifiers that name ranking/scoring/budget concepts. Checked against
# every Name/Attribute the adapter's AST references — not a text grep, so
# `additionalContext`/`hookSpecificOutput` (this file's own necessary
# vocabulary) can't collide with it.
_RETRIEVAL_IDENTIFIER_RE = re.compile(
    r"^(rank\w*|score\w*|sort\w*|relevance\w*|bm25\w*|budget\w*|token_cost\w*|estimate_tokens\w*)$",
    re.IGNORECASE,
)


def _scan_for_retrieval_logic(source: str) -> list[str]:
    """Return a list of violation descriptions, or ``[]`` if clean.

    Three independent checks, each aimed at one clause of AC2:
    - **No SQL**: no import of ``sqlite3`` or another module that itself
      talks to the index/telemetry directly, and no string literal shaped
      like a SQL statement.
    - **No ranking**: no identifier from the rank/score/sort/relevance
      vocabulary, and no call to the builtin ``sorted`` or a ``.sort()``
      method.
    - **No budget arithmetic**: no arithmetic expression (``BinOp``) at
      all — a thin adapter that only parses JSON and wraps a string needs
      literally zero arithmetic, so this is a clean, non-heuristic proxy
      for "no budget arithmetic" specifically (budget packing is
      necessarily arithmetic; forbidding all arithmetic forbids it as a
      strict subset without having to name every budget-shaped variable).
    """
    violations: list[str] = []
    tree = ast.parse(source)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _FORBIDDEN_IMPORT_MODULES or alias.name == "sqlite3":
                    violations.append(f"forbidden import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod in _FORBIDDEN_IMPORT_MODULES:
                violations.append(f"forbidden import-from: {mod}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _SQL_STATEMENT_RE.search(node.value):
                violations.append(f"SQL-shaped string literal: {node.value!r}")
        elif isinstance(node, ast.Name):
            if _RETRIEVAL_IDENTIFIER_RE.match(node.id):
                violations.append(f"ranking/budget identifier: {node.id}")
        elif isinstance(node, ast.Attribute):
            if _RETRIEVAL_IDENTIFIER_RE.match(node.attr):
                violations.append(f"ranking/budget attribute: {node.attr}")
            if node.attr == "sort":
                violations.append("in-place .sort() call")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "sorted"
        ):
            violations.append("sorted() call")
        elif isinstance(node, ast.BinOp) and not isinstance(
            node.op, (ast.BitOr, ast.BitAnd, ast.BitXor, ast.LShift, ast.RShift)
        ):
            # Excludes the bitwise-op family: `from __future__ import
            # annotations` still parses a PEP 604 `list[str] | None` type
            # hint as `ast.BinOp(op=BitOr)` — a type annotation, not
            # arithmetic. Everything else (`+ - * / // % **`) is real
            # arithmetic and stays forbidden.
            violations.append(f"arithmetic expression ({type(node.op).__name__})")

    return violations


class TestAC2NoRetrievalLogic:
    def test_adapter_source_is_clean(self) -> None:
        source = ADAPTER_PY.read_text(encoding="utf-8")
        violations = _scan_for_retrieval_logic(source)
        assert violations == [], (
            f"the adapter's own source must contain no SQL, ranking, or budget "
            f"arithmetic (issue athenaeum#1621 AC2); found: {violations}"
        )

    def test_guard_detects_sql_offender(self) -> None:
        offender = "import sqlite3\nQ = 'SELECT filename FROM wiki WHERE 1'\n"
        assert any("SQL" in v or "sqlite3" in v for v in _scan_for_retrieval_logic(offender))

    def test_guard_detects_ranking_offender(self) -> None:
        offender = "candidates = []\ncandidates.sort(key=lambda c: c['rank'])\n"
        assert any("sort" in v.lower() for v in _scan_for_retrieval_logic(offender))

    def test_guard_detects_sorted_call_offender(self) -> None:
        offender = "candidates = sorted([], key=lambda c: c['relevance'])\n"
        assert any("sorted" in v for v in _scan_for_retrieval_logic(offender))

    def test_guard_detects_budget_arithmetic_offender(self) -> None:
        offender = "budget = 1200\nused = budget - 400\n"
        assert any("arithmetic" in v for v in _scan_for_retrieval_logic(offender))

    def test_guard_is_clean_on_the_thin_shape(self) -> None:
        """Negative control on the checker itself: legitimate adapter-shaped
        code (JSON parse + dict wrap, no retrieval vocabulary) must NOT
        trip any of the three checks."""
        clean = (
            "import json\n"
            "def f(payload):\n"
            "    data = json.loads(payload)\n"
            "    return json.dumps({'hookSpecificOutput': {'additionalContext': data}})\n"
        )
        assert _scan_for_retrieval_logic(clean) == []


# ---------------------------------------------------------------------------
# AC3 — fail-safe: exit 0 and print nothing on no-match, core failure, or
# malformed input
# ---------------------------------------------------------------------------


class TestAC3FailSafe:
    def test_no_matching_pages_prints_nothing(self, tmp_path: Path) -> None:
        """No fixture row matches the prompt at all — an empty FTS5 index."""
        _build_index(tmp_path / "wiki-index.db", 0)
        stdin_payload = json.dumps({"prompt": "zzzznonexistentqueryzzzz", "session_id": "s"})
        result = _run_adapter(stdin_payload, cache_dir=tmp_path)
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""

    def test_core_raising_prints_nothing(self, tmp_path: Path) -> None:
        """A genuinely corrupt index — not a code fixture, a real failure
        mode `build_context` does not itself catch (an unreadable/not-a-
        database file raises `sqlite3.DatabaseError` out of
        `_probe_schema`, uncaught by the core — see that module's own
        try/except boundaries, which stop at `sqlite3.OperationalError`
        inside `_query_fts5`, not at connection/schema-probe time)."""
        (tmp_path / "wiki-index.db").write_bytes(b"not a sqlite database\x00\x01\x02")
        stdin_payload = json.dumps({"prompt": "some ordinary prompt words", "session_id": "s"})
        result = _run_adapter(stdin_payload, cache_dir=tmp_path)
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""

    def test_core_raising_prints_nothing_in_process(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Same claim as above, exercised in-process against `main()`
        directly so the failure is unambiguously attributed to the
        adapter's own `except Exception` (not to some other process-level
        accident like a segfault swallowing output)."""
        sys.path.insert(0, SRC)
        try:
            import athenaeum.claude_code_adapter as adapter
            import athenaeum.context as context_mod

            def _raise(*a, **k):
                raise RuntimeError("simulated core failure")

            monkeypatch.setattr(context_mod, "build_context_for_turn", _raise)
            # Point ATHENAEUM_CACHE_DIR at an empty tmp dir (issue athenaeum#1661):
            # `main()` now calls `_load_config_env` unconditionally, before the
            # mocked core is ever reached, so an in-process test must not read
            # whatever `~/.cache/athenaeum/config.env` happens to exist on the
            # box running this suite.
            monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
            monkeypatch.setattr(
                sys, "stdin", io.StringIO(json.dumps({"prompt": "hello there", "session_id": "s"}))
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = adapter.main()
            assert rc == 0
            assert buf.getvalue() == ""
        finally:
            sys.path.remove(SRC)

    def test_malformed_stdin_json_prints_nothing(self, tmp_path: Path) -> None:
        result = _run_adapter("{not valid json at all", cache_dir=tmp_path)
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""

    def test_absent_stdin_prints_nothing(self, tmp_path: Path) -> None:
        result = _run_adapter("", cache_dir=tmp_path)
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""

    def test_missing_prompt_key_prints_nothing(self, tmp_path: Path) -> None:
        result = _run_adapter(json.dumps({"session_id": "s"}), cache_dir=tmp_path)
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""


# ---------------------------------------------------------------------------
# athenaeum#1661 AC — API key present only in config.env reaches LLM topic
# extraction, and existing process env wins over the file
# ---------------------------------------------------------------------------


class TestConfigEnvLoading:
    """Counter-example this defeats: an adapter that never reads
    ``config.env``, so an operator's cached ``ANTHROPIC_API_KEY`` never
    reaches the LLM topic extractor and recall silently degrades to the
    regex fallback — the athenaeum#1361 query-10 regression this issue
    exists to fix."""

    def test_config_env_key_reaches_extract_topics(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, _context_mod = imported_adapter
        secret = "sk-athenaeum-configenv-only-4f8b2c1a"
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        (tmp_path / "config.env").write_text(f"ANTHROPIC_API_KEY={secret}\n", encoding="utf-8")

        captured: dict[str, object] = {}

        def _fake_extract_topics(prompt, timeout=3.0, config=None, **kwargs):
            captured["called"] = True
            captured["key_seen"] = os.environ.get("ANTHROPIC_API_KEY")
            return []

        monkeypatch.setattr("athenaeum.query_topics.extract_topics", _fake_extract_topics)
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        try:
            rc = adapter.main()
        finally:
            # `_load_config_env` mutates the real process env directly (by
            # design — see its docstring); `monkeypatch` only auto-reverts
            # env vars IT set, so a key the code under test wrote must be
            # cleaned up by hand or it leaks into every later test in this
            # process.
            os.environ.pop("ANTHROPIC_API_KEY", None)

        assert rc == 0
        assert captured.get("called") is True, "LLM extraction path was never reached"
        assert captured.get("key_seen") == secret, (
            "config.env's ANTHROPIC_API_KEY was not in the process env by the "
            "time LLM topic extraction ran"
        )

    def test_process_env_wins_over_config_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        """Issue athenaeum#1661 Plan item 1: a key already set in the process
        env is never overwritten by config.env — the opposite of plain
        ``source``'s last-write-wins precedence."""
        adapter, _context_mod = imported_adapter
        monkeypatch.setenv("ANTHROPIC_API_KEY", "already-set-in-process-env")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        (tmp_path / "config.env").write_text(
            "ANTHROPIC_API_KEY=should-never-win\n", encoding="utf-8"
        )

        captured: dict[str, object] = {}

        def _fake_extract_topics(prompt, timeout=3.0, config=None, **kwargs):
            captured["key_seen"] = os.environ.get("ANTHROPIC_API_KEY")
            return []

        monkeypatch.setattr("athenaeum.query_topics.extract_topics", _fake_extract_topics)
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        assert captured.get("key_seen") == "already-set-in-process-env"

    def test_missing_config_env_is_a_silent_noop(
        self, tmp_path: Path, imported_adapter: tuple[object, object]
    ) -> None:
        """No ``config.env`` file at all must not raise or touch the env."""
        adapter, _context_mod = imported_adapter
        before = child_environ(os.environ)
        adapter._load_config_env(tmp_path)
        changed = changed_names(before, os.environ)
        assert changed == []

    def test_comments_and_blank_lines_are_skipped(
        self, tmp_path: Path, imported_adapter: tuple[object, object]
    ) -> None:
        adapter, _context_mod = imported_adapter
        (tmp_path / "config.env").write_text(
            "\n# a comment\nSOME_ATHENAEUM_TEST_KNOB=configured\n\n# trailing\n",
            encoding="utf-8",
        )
        before = "SOME_ATHENAEUM_TEST_KNOB" in os.environ
        assert not before, "test pollution from an earlier test — fix the leaking test"
        try:
            adapter._load_config_env(tmp_path)
            loaded = os.environ.get("SOME_ATHENAEUM_TEST_KNOB") == "configured"
            assert loaded
        finally:
            os.environ.pop("SOME_ATHENAEUM_TEST_KNOB", None)


# ---------------------------------------------------------------------------
# athenaeum#1661 AC — AUTO_RECALL=false produces no output and exit 0
# ---------------------------------------------------------------------------


class TestAutoRecallKillSwitch:
    """Counter-example this defeats: an adapter that ignores ``AUTO_RECALL``
    entirely, so an operator who disabled unprompted recall still gets a
    pushed context block on every turn."""

    def test_auto_recall_false_produces_no_output(self, tmp_path: Path) -> None:
        extra_row = (
            "autorecall-page.md",
            "Autorecall Page",
            "autorecall",
            "",
            "would otherwise match this prompt",
            "|__access_open__|",
            "reference",
            "warm",
        )
        _build_index(tmp_path / "wiki-index.db", 0, extra_rows=[extra_row])
        stdin_payload = json.dumps({"prompt": "autorecall page lookup", "session_id": "s"})

        result = _run_adapter(stdin_payload, cache_dir=tmp_path, extra_env={"AUTO_RECALL": "false"})
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""

    def test_auto_recall_off_spelling_disables(self, tmp_path: Path) -> None:
        """Every off spelling of the one on/off rule disables, not just the
        literal ``"false"`` (``0`` here)."""
        extra_row = (
            "autorecall-page2.md",
            "Autorecall Page Two",
            "autorecall",
            "",
            "would otherwise match this prompt",
            "|__access_open__|",
            "reference",
            "warm",
        )
        _build_index(tmp_path / "wiki-index.db", 0, extra_rows=[extra_row])
        stdin_payload = json.dumps({"prompt": "autorecall page lookup", "session_id": "s"})

        result = _run_adapter(stdin_payload, cache_dir=tmp_path, extra_env={"AUTO_RECALL": "0"})
        assert result.returncode == 0
        assert result.stdout == ""

    def test_auto_recall_unset_defaults_to_enabled(self, tmp_path: Path) -> None:
        """Sanity/negative control: with ``AUTO_RECALL`` unset, the same
        fixture and prompt DO produce output — proving the two tests above
        fail for the right reason, not because the fixture never matches."""
        extra_row = (
            "autorecall-page3.md",
            "Autorecall Page Three",
            "autorecall",
            "",
            "would otherwise match this prompt",
            "|__access_open__|",
            "reference",
            "warm",
        )
        _build_index(tmp_path / "wiki-index.db", 0, extra_rows=[extra_row])
        stdin_payload = json.dumps({"prompt": "autorecall page lookup", "session_id": "s"})

        result = _run_adapter(stdin_payload, cache_dir=tmp_path)
        assert result.returncode == 0
        assert result.stdout != "", "fixture never matched — the disabled-tests above are vacuous"


# ---------------------------------------------------------------------------
# athenaeum#1661 AC — SEARCH_BACKEND=vector reaches the core as the vector
# backend
# ---------------------------------------------------------------------------


class TestSearchBackendPassthrough:
    """Counter-example this defeats: an adapter that always calls the core
    with the ``"fts5"`` default, so ``SEARCH_BACKEND=vector`` is silently
    ignored."""

    def test_search_backend_vector_is_forwarded(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, context_mod = imported_adapter
        captured: dict[str, object] = {}

        def _fake_build_context_for_turn(prompt, session_id, *, cache_dir, **kwargs):
            captured["search_backend"] = kwargs.get("search_backend")
            return {"render": {"text": "", "preamble": "x"}, "candidates": []}

        monkeypatch.setattr(context_mod, "build_context_for_turn", _fake_build_context_for_turn)
        monkeypatch.setenv("SEARCH_BACKEND", "vector")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        assert captured.get("search_backend") == "vector"

    def test_search_backend_defaults_to_vector(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, context_mod = imported_adapter
        captured: dict[str, object] = {}

        def _fake_build_context_for_turn(prompt, session_id, *, cache_dir, **kwargs):
            captured["search_backend"] = kwargs.get("search_backend")
            return {"render": {"text": "", "preamble": "x"}, "candidates": []}

        monkeypatch.setattr(context_mod, "build_context_for_turn", _fake_build_context_for_turn)
        monkeypatch.delenv("SEARCH_BACKEND", raising=False)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        assert captured.get("search_backend") == "vector"  # issue athenaeum#1825


# ---------------------------------------------------------------------------
# athenaeum#1361 replay finding — the adapter must forward the shell hook's
# recall-cap ceiling (default 7), not the core's own n=3 default.
#
# The 2026-09-15 operator replay on athenaeum#1361 only sampled hit IDENTITY on a
# 3-candidate render and missed this: the shell hook
# (examples/claude-code/user-prompt-recall.sh) resolves
# ATHENAEUM_RECALL_CAP_CEILING / RECALL_CAP_CEILING (yaml-cached into
# config.env by session-start-recall.sh) with a default of
# athenaeum.recall_settings.RECALL_CAP_CEILING_DEFAULT (7) and renders that many
# bullets. The adapter never called build_context_for_turn with an ``n=``
# at all, so it silently rode the core's own ``n=3`` default — every turn
# lost whatever the shell hook would have rendered as bullets 4-7, on
# every query, independent of the athenaeum#1661 config.env/LLM fix.
# ---------------------------------------------------------------------------


class TestRecallCapCeilingPassthrough:
    """Counter-example this defeats: an adapter that never resolves the
    ceiling and always calls the core with its n=3 default, so pages the
    shell hook would have surfaced (bullets 4 through the ceiling) become
    silently unreachable through the adapter."""

    def test_default_ceiling_is_forwarded_as_n(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, context_mod = imported_adapter
        captured: dict[str, object] = {}

        def _fake_build_context_for_turn(prompt, session_id, *, cache_dir, **kwargs):
            captured["n"] = kwargs.get("n")
            return {"render": {"text": "", "preamble": "x"}, "candidates": []}

        monkeypatch.setattr(context_mod, "build_context_for_turn", _fake_build_context_for_turn)
        monkeypatch.delenv("ATHENAEUM_RECALL_CAP_CEILING", raising=False)
        monkeypatch.delenv("RECALL_CAP_CEILING", raising=False)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        assert captured.get("n") == 7  # athenaeum.recall_settings.RECALL_CAP_CEILING_DEFAULT

    def test_atheneaum_recall_cap_ceiling_env_override_is_forwarded(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, context_mod = imported_adapter
        captured: dict[str, object] = {}

        def _fake_build_context_for_turn(prompt, session_id, *, cache_dir, **kwargs):
            captured["n"] = kwargs.get("n")
            return {"render": {"text": "", "preamble": "x"}, "candidates": []}

        monkeypatch.setattr(context_mod, "build_context_for_turn", _fake_build_context_for_turn)
        monkeypatch.setenv("ATHENAEUM_RECALL_CAP_CEILING", "4")
        monkeypatch.delenv("RECALL_CAP_CEILING", raising=False)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        assert captured.get("n") == 4

    def test_yaml_cached_recall_cap_ceiling_env_is_forwarded(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        """``RECALL_CAP_CEILING`` (no ``ATHENAEUM_`` prefix) is the name
        ``session-start-recall.sh`` caches ``recall.cap.ceiling`` into
        ``config.env`` under — mirrors the shell hook's own
        ``${ATHENAEUM_RECALL_CAP_CEILING:-${RECALL_CAP_CEILING:-7}}``
        two-tier fallback."""
        adapter, context_mod = imported_adapter
        captured: dict[str, object] = {}

        def _fake_build_context_for_turn(prompt, session_id, *, cache_dir, **kwargs):
            captured["n"] = kwargs.get("n")
            return {"render": {"text": "", "preamble": "x"}, "candidates": []}

        monkeypatch.setattr(context_mod, "build_context_for_turn", _fake_build_context_for_turn)
        monkeypatch.delenv("ATHENAEUM_RECALL_CAP_CEILING", raising=False)
        monkeypatch.setenv("RECALL_CAP_CEILING", "5")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        assert captured.get("n") == 5

    def test_atheneaum_prefixed_env_wins_over_yaml_cached(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, context_mod = imported_adapter
        captured: dict[str, object] = {}

        def _fake_build_context_for_turn(prompt, session_id, *, cache_dir, **kwargs):
            captured["n"] = kwargs.get("n")
            return {"render": {"text": "", "preamble": "x"}, "candidates": []}

        monkeypatch.setattr(context_mod, "build_context_for_turn", _fake_build_context_for_turn)
        monkeypatch.setenv("ATHENAEUM_RECALL_CAP_CEILING", "3")
        monkeypatch.setenv("RECALL_CAP_CEILING", "9")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        assert captured.get("n") == 3

    @pytest.mark.parametrize("bad_value", ["0", "-3", "not-a-number", ""])
    def test_malformed_ceiling_env_falls_back_to_default(
        self,
        bad_value: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        """Mirrors the shell hook's own ``case ''|*[!0-9]*) CEILING=7 ;; 0) CEILING=7 ;;``
        guard: a non-numeric or non-positive override must not reach the
        core as ``n``."""
        adapter, context_mod = imported_adapter
        captured: dict[str, object] = {}

        def _fake_build_context_for_turn(prompt, session_id, *, cache_dir, **kwargs):
            captured["n"] = kwargs.get("n")
            return {"render": {"text": "", "preamble": "x"}, "candidates": []}

        monkeypatch.setattr(context_mod, "build_context_for_turn", _fake_build_context_for_turn)
        monkeypatch.setenv("ATHENAEUM_RECALL_CAP_CEILING", bad_value)
        monkeypatch.delenv("RECALL_CAP_CEILING", raising=False)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        assert captured.get("n") == 7

    def test_ceiling_actually_bounds_end_to_end_render_count(self, tmp_path: Path) -> None:
        """End-to-end (subprocess, real fixture index, no mocking): with a
        ceiling of 5 and 10 matching pages available, the rendered bullet
        count must be 5, not the core's own n=3 default."""
        _build_index(tmp_path / "wiki-index.db", 10)
        stdin_payload = json.dumps({"prompt": "filler page description records", "session_id": "s"})

        result = _run_adapter(
            stdin_payload,
            cache_dir=tmp_path,
            extra_env={"ATHENAEUM_RECALL_CAP_CEILING": "5"},
        )

        assert result.returncode == 0
        payload = json.loads(result.stdout)
        bullets = [
            line
            for line in payload["hookSpecificOutput"]["additionalContext"].splitlines()
            if line.strip().startswith("-")
        ]
        assert len(bullets) == 5, (
            f"expected 5 rendered bullets (the configured ceiling), got {len(bullets)} "
            "— the adapter is still capping at the core's n=3 default"
        )


# ---------------------------------------------------------------------------
# issue athenaeum#2538 AC8 — the per-turn hook bullet names a child's
# parent. The MECHANISM lives in athenaeum.context (Candidate.parent_name /
# _resolve_parent_names); this class proves the adapter actually WIRES it
# by passing `store` through to `build_context_for_turn` -- the
# counter-example this defeats is a resolver that exists but is never
# called from the real per-turn hook (mechanism without wiring).
# ---------------------------------------------------------------------------


class TestParentNameWiringPassthrough:
    def test_store_is_forwarded_to_build_context_for_turn(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, context_mod = imported_adapter
        captured: dict[str, object] = {}

        def _fake_build_context_for_turn(prompt, session_id, *, cache_dir, **kwargs):
            captured["store"] = kwargs.get("store")
            return {"render": {"text": "", "preamble": "x"}, "candidates": []}

        monkeypatch.setattr(context_mod, "build_context_for_turn", _fake_build_context_for_turn)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        forwarded = captured.get("store")
        assert forwarded is not None
        assert str(forwarded.directory("wiki")).endswith("wiki")

    def test_a_store_that_cannot_be_opened_skips_recall_and_says_so(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        imported_adapter: tuple[object, object],
    ) -> None:
        """athenaeum#3919: no settings-free store. A store that cannot be opened
        skips this turn's recall, exits 0 and names the reason on stdout."""
        adapter, context_mod = imported_adapter
        calls: list[object] = []

        def _fake_build_context_for_turn(prompt, session_id, *, cache_dir, **kwargs):
            calls.append(kwargs)
            return {"render": {"text": "", "preamble": "x"}, "candidates": []}

        def _refuse(*args, **kwargs):
            raise RuntimeError("no store")

        monkeypatch.setattr(context_mod, "build_context_for_turn", _fake_build_context_for_turn)
        monkeypatch.setattr("athenaeum.storage.facade_for", _refuse)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        assert adapter.main() == 0
        assert calls == []
        out = json.loads(capsys.readouterr().out)
        assert out == {
            "systemMessage": (
                "athenaeum: knowledge store could not be opened, recall skipped: no store"
            )
        }


class TestInvalidStorageConfig:
    """athenaeum#3919 (operator ruling 2026-12-23): with an invalid storage config
    the hook skips its work, exits 0 and tells the user in one line on STDOUT,
    because a deployment may run it as ``<command> 2>/dev/null || true``."""

    @staticmethod
    def _bad_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        root = tmp_path / "bad-root"
        root.mkdir()
        (root / "athenaeum.yaml").write_text("storage:\n  backend: bogus\n", encoding="utf-8")
        monkeypatch.setenv("KNOWLEDGE_ROOT", str(root))
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
        return root

    def test_prompt_turn_skips_recall_and_prints_a_system_message(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, context_mod = imported_adapter
        self._bad_root(tmp_path, monkeypatch)
        calls: list[object] = []
        monkeypatch.setattr(
            context_mod, "build_context_for_turn", lambda *a, **k: calls.append(k)
        )
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        assert adapter.main() == 0
        captured = capsys.readouterr()
        assert calls == []
        message = json.loads(captured.out)["systemMessage"]
        assert message.startswith("athenaeum: storage config invalid, recall skipped: ")
        assert "bogus" in message
        assert "\n" not in message

    def test_session_start_skips_the_digest_and_prints_a_system_message(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, _context_mod = imported_adapter
        self._bad_root(tmp_path, monkeypatch)
        monkeypatch.setattr(
            sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "SessionStart"}))
        )

        assert adapter.main(["--session-start"]) == 0
        message = json.loads(capsys.readouterr().out)["systemMessage"]
        assert message.startswith(
            "athenaeum: storage config invalid, session-start digest skipped: "
        )


# ---------------------------------------------------------------------------
# athenaeum#1661 AC — prompts shorter than 8 characters produce no output
# ---------------------------------------------------------------------------


class TestMinimumPromptLength:
    """Counter-example this defeats: an adapter that only checks for an
    empty prompt, so a 1-7 character prompt still triggers a push (and,
    with a hair-trigger LLM extractor, wastes a round-trip on essentially
    no signal)."""

    def test_seven_char_prompt_produces_no_output(self, tmp_path: Path) -> None:
        extra_row = (
            "shortprompt7.md",
            "gadgetx",
            "gadgetx",
            "",
            "gadgetx",
            "|__access_open__|",
            "reference",
            "warm",
        )
        _build_index(tmp_path / "wiki-index.db", 0, extra_rows=[extra_row])
        prompt = "gadgetx"
        assert len(prompt) == 7
        stdin_payload = json.dumps({"prompt": prompt, "session_id": "s"})

        result = _run_adapter(stdin_payload, cache_dir=tmp_path)
        assert result.returncode == 0
        assert result.stdout == ""

    def test_eight_char_prompt_is_processed(self, tmp_path: Path) -> None:
        """Boundary control: the SAME construction one character longer must
        NOT be gated — proving the 7-char case above is skipped because of
        length, not because the fixture never matches."""
        extra_row = (
            "shortprompt8.md",
            "gadgetxx",
            "gadgetxx",
            "",
            "gadgetxx",
            "|__access_open__|",
            "reference",
            "warm",
        )
        _build_index(tmp_path / "wiki-index.db", 0, extra_rows=[extra_row])
        prompt = "gadgetxx"
        assert len(prompt) == 8
        stdin_payload = json.dumps({"prompt": prompt, "session_id": "s"})

        result = _run_adapter(stdin_payload, cache_dir=tmp_path)
        assert result.returncode == 0
        assert result.stdout != "", "8-char prompt was gated — boundary is off by one"


# ---------------------------------------------------------------------------
# athenaeum#1661 AC — rendered additionalContext starts with the shell
# hook's preamble
# ---------------------------------------------------------------------------


class TestPreamble:
    """Counter-example this defeats: an adapter that prints the bare
    ``render.text`` with no preamble, so the pushed block never tells the
    reading session it can issue an explicit ``recall`` for more."""

    def test_additional_context_starts_with_shell_preamble(self, tmp_path: Path) -> None:
        extra_row = (
            "preamble-page.md",
            "Preamble Widget",
            "preamble",
            "",
            "the only preamble-widget page in this fixture",
            "|__access_open__|",
            "reference",
            "warm",
        )
        _build_index(tmp_path / "wiki-index.db", 0, extra_rows=[extra_row])
        stdin_payload = json.dumps({"prompt": "preamble widget lookup", "session_id": "s"})

        result = _run_adapter(stdin_payload, cache_dir=tmp_path)
        assert result.returncode == 0, result.stderr
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        assert len(lines) == 1, f"expected one JSON line, got: {result.stdout!r}"
        hook_output = json.loads(lines[0])
        additional_context = hook_output["hookSpecificOutput"]["additionalContext"]

        expected_preamble = (
            "[Knowledge context] Wiki pages relevant to this message "
            "(use `recall` MCP tool for full details):"
        )
        assert additional_context.startswith(expected_preamble), additional_context
        # And the shell hook's exact separator between preamble and matches.
        assert additional_context[len(expected_preamble)] == "\n"


# ---------------------------------------------------------------------------
# athenaeum#1661 AC6 — no secret value is ever written to stdout, stderr,
# or logs
# ---------------------------------------------------------------------------


class TestAC6NoSecretLeakage:
    """Counter-example this defeats: a `config.env`-sourced secret reaching
    stdout/stderr via a raw print, an uncaught exception's repr, or a
    library's ``logging.warning`` hitting Python's ``logging.lastResort``
    stderr handler (which fires by default when nothing configures a
    handler — exactly this adapter's runtime)."""

    _SECRET = "sk-athenaeum-test-DO-NOT-LEAK-9f31ad"

    def test_secret_does_not_leak_on_success_path(self, tmp_path: Path) -> None:
        (tmp_path / "config.env").write_text(
            f"ANTHROPIC_API_KEY={self._SECRET}\n", encoding="utf-8"
        )
        _build_index(tmp_path / "wiki-index.db", 0)
        stdin_payload = json.dumps(
            {"prompt": "a moderately long prompt with no fixture match", "session_id": "s"}
        )

        result = _run_adapter(stdin_payload, cache_dir=tmp_path)

        assert result.returncode == 0
        assert self._SECRET not in result.stdout
        assert self._SECRET not in result.stderr

    def test_secret_does_not_leak_when_core_raises(self, tmp_path: Path) -> None:
        (tmp_path / "config.env").write_text(
            f"ANTHROPIC_API_KEY={self._SECRET}\n", encoding="utf-8"
        )
        # A genuinely corrupt index (same fixture shape as TestAC3FailSafe's
        # equivalent case) forces `build_context` to raise past this
        # adapter's own try/except boundaries.
        (tmp_path / "wiki-index.db").write_bytes(b"not a sqlite database\x00\x01\x02")
        stdin_payload = json.dumps({"prompt": "some ordinary prompt words", "session_id": "s"})

        result = _run_adapter(stdin_payload, cache_dir=tmp_path)

        assert result.returncode == 0
        assert self._SECRET not in result.stdout
        assert self._SECRET not in result.stderr

    def test_load_config_env_never_prints(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], imported_adapter
    ) -> None:
        """Directly exercises `_load_config_env` in-process — the one
        function in this module that ever reads a secret value at all —
        against `capsys`, independent of whatever the core does or does
        not log."""
        adapter, _context_mod = imported_adapter
        (tmp_path / "config.env").write_text(
            f"ANTHROPIC_API_KEY={self._SECRET}\nSOME_OTHER_TOKEN=another-secret-value\n",
            encoding="utf-8",
        )
        try:
            adapter._load_config_env(tmp_path)
            captured = capsys.readouterr()
        finally:
            os.environ.pop("ANTHROPIC_API_KEY", None)
            os.environ.pop("SOME_OTHER_TOKEN", None)

        assert self._SECRET not in captured.out
        assert self._SECRET not in captured.err
        assert "another-secret-value" not in captured.out
        assert "another-secret-value" not in captured.err


# ---------------------------------------------------------------------------
# athenaeum#2149 AC — witness-ledger wiring: gated, ordered before AUTO_RECALL
# and the length check, and silently no-op on failure.
# ---------------------------------------------------------------------------


@pytest.fixture
def subprocess_witness_dir(tmp_path: Path) -> Iterator[Path]:
    """The ledger directory the adapter subprocess writes, cleared of
    append-only protection at teardown (athenaeum#2335).

    ``athenaeum_witness`` flags a new ledger's first partition append-only
    (``chflags uappnd`` on macOS, ``chattr +a`` on Linux), and on macOS that
    flag blocks *deleting* the file, so pytest cannot remove the directory
    afterwards. The autouse teardown in
    ``tests/fixtures/witness_append_only_guard.py`` clears whatever the
    ledger protected *in this process*, which is not these tests: ``_run_adapter``
    runs the adapter in a CHILD process, so the protected path was recorded in
    that child's registry and died with it. Walking the tree is the only way
    the parent can find it. These two were the last leak the session guard
    turned up across the full suite -- the ``.../witness`` directories
    athenaeum#2335's ``rm_rf`` evidence named.

    A fixture rather than a line at the end of each test body so the clear
    also runs when a test FAILS, and so the no-write case is covered too: if
    ``test_disabled_by_default_...`` ever regresses into writing a ledger, it
    does not start leaking as well. Clearing a directory that was never
    created is a documented no-op.
    """
    witness_dir = tmp_path / "witness"
    yield witness_dir
    from tests import witness_helpers

    witness_helpers.clear_append_only_protection_under(witness_dir)


class TestWitnessLedgerWiring:
    """Counter-example this defeats: an adapter that either never calls the
    witness path at all, or calls it only AFTER the ``AUTO_RECALL``/length
    gates -- both would silently lose witness coverage for exactly the
    turns those gates are designed to skip for recall purposes."""

    def test_disabled_by_default_writes_no_line_and_no_error_log(
        self, tmp_path: Path, subprocess_witness_dir: Path
    ) -> None:
        witness_dir = subprocess_witness_dir
        stdin_payload = json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
        result = _run_adapter(
            stdin_payload,
            cache_dir=tmp_path,
            extra_env={"ATHENAEUM_WITNESS_DIR": str(witness_dir), "AUTO_RECALL": "false"},
        )
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""
        assert not witness_dir.exists()
        assert not (tmp_path / "witness_hook_errors.jsonl").exists()

    def test_enabled_writes_a_line_even_when_auto_recall_is_false(
        self, tmp_path: Path, subprocess_witness_dir: Path
    ) -> None:
        witness_dir = subprocess_witness_dir
        stdin_payload = json.dumps({"prompt": "whatever happens here", "session_id": "s1"})
        result = _run_adapter(
            stdin_payload,
            cache_dir=tmp_path,
            extra_env={
                "ATHENAEUM_WITNESS_DIR": str(witness_dir),
                "ATHENAEUM_WITNESS_LEDGER_ENABLED": "true",
                "AUTO_RECALL": "false",
            },
        )
        assert result.returncode == 0
        assert result.stdout == ""  # AUTO_RECALL=false still suppresses the recall push
        assert result.stderr == ""

        from tests import witness_helpers

        assert witness_helpers.list_partitions(witness_dir) != []

    def test_enabled_writes_a_line_for_a_three_char_prompt(
        self, tmp_path: Path, subprocess_witness_dir: Path
    ) -> None:
        witness_dir = subprocess_witness_dir
        prompt = "hey"
        assert len(prompt) == 3
        stdin_payload = json.dumps({"prompt": prompt, "session_id": "s1"})
        result = _run_adapter(
            stdin_payload,
            cache_dir=tmp_path,
            extra_env={
                "ATHENAEUM_WITNESS_DIR": str(witness_dir),
                "ATHENAEUM_WITNESS_LEDGER_ENABLED": "true",
            },
        )
        assert result.returncode == 0
        assert result.stdout == ""  # too short for recall, but the witness still fires
        assert result.stderr == ""

        from tests import witness_helpers

        assert witness_helpers.list_partitions(witness_dir) != []

    def test_a_malformed_config_env_cannot_abort_session_end(self, tmp_path: Path) -> None:
        """`witness_session_end` must swallow EVERYTHING, including the
        `_load_config_env` call and the gate read.

        Those two sat outside the try/except, so one stray non-UTF-8 byte in
        `config.env` raised `UnicodeDecodeError` straight out of the witness
        and aborted `athenaeum session-end` itself. A witness that can break
        the thing it observes is strictly worse than no witness -- this path
        exists on the promise that it cannot affect the caller's result or
        exit code.
        """
        (tmp_path / "config.env").write_bytes(b"ATHENAEUM_WITNESS_LEDGER_ENABLED=true\n\xff\xfe\n")

        sys.path.insert(0, SRC)
        try:
            from athenaeum.claude_code_adapter import witness_session_end
        finally:
            sys.path.remove(SRC)

        # The assertion IS that this returns rather than raising.
        witness_session_end(tmp_path)

        errors = tmp_path / "witness_hook_errors.jsonl"
        assert errors.exists()
        records = [json.loads(line) for line in errors.read_text().splitlines() if line.strip()]
        assert len(records) == 1
        assert records[0]["error"] == "UnicodeDecodeError"
        assert set(records[0]) == {"ts", "error", "step"}  # never any text
        assert records[0]["step"] == "load-config"

    def test_simulated_import_error_writes_exactly_one_error_line_stdout_unchanged(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        """An ``athenaeum_witness`` that fails to import (e.g. a stale editable
        install) must never surface as hook noise -- it degrades to exactly
        one line in the hook's own error log, with stdout byte-identical to
        the no-witness-at-all path."""
        adapter, _context_mod = imported_adapter
        monkeypatch.setitem(sys.modules, "athenaeum_witness", None)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("AUTO_RECALL", "false")
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"prompt": "whatever happens here", "session_id": "s"})),
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = adapter.main()

        assert rc == 0
        assert buf.getvalue() == ""

        error_log = tmp_path / "witness_hook_errors.jsonl"
        lines = [ln for ln in error_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert set(record.keys()) == {"ts", "error", "step", "import_error"}
        assert record["step"] == "import"
        # CPython raises the concrete `ModuleNotFoundError` subclass for a
        # `None`-in-sys.modules import failure, not the bare `ImportError`
        # base class -- `_log_witness_error` records the exact class name.
        assert record["error"] == "ModuleNotFoundError"


# ---------------------------------------------------------------------------
# Issue athenaeum#2156 -- periodic in-session anchor: due-check, spawn
# guard, and zero-added-latency.
# ---------------------------------------------------------------------------


class _FakeAnchorProcess:
    """Stands in for the real `subprocess.Popen` return value. `wait()`/
    `communicate()` raise if ever called -- the hook must never wait on
    the detached child it spawns."""

    def wait(self, *args: object, **kwargs: object) -> int:
        raise AssertionError("the hook must never wait() on the spawned anchor process")

    def communicate(self, *args: object, **kwargs: object) -> tuple[bytes, bytes]:
        raise AssertionError("the hook must never communicate() with the spawned anchor process")


def _fake_popen(calls: list[dict]):
    """Intercept ONLY the ``athenaeum_witness.cli anchor`` spawn shape and
    record it; every other ``Popen`` call (e.g. ``record_turn``'s own
    ``ps`` probes, via ``subprocess.run``) passes through to the REAL
    ``subprocess.Popen`` untouched -- this helper patches the process-wide
    ``subprocess.Popen``, so anything narrower would silently swallow
    unrelated subprocess traffic the witness path itself needs."""
    real_popen = subprocess.Popen

    def _popen(argv: list[str], **kwargs: object):
        if list(argv)[:3] == [sys.executable, "-m", "athenaeum_witness.cli"]:
            calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
            return _FakeAnchorProcess()
        return real_popen(argv, **kwargs)

    return _popen


class TestPeriodicAnchorSpawn:
    """Counter-example this defeats: a hook that either never checks for a
    due periodic anchor, checks but blocks on the network itself, or lets
    two concurrent sessions both spawn a process for the same interval."""

    def test_due_spawns_exactly_one_detached_process(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, _context_mod = imported_adapter
        import athenaeum_witness.anchor_schedule as sched_mod

        calls: list[dict] = []
        monkeypatch.setattr(sched_mod, "_claim_periodic_anchor_slot", lambda *a, **k: True)
        monkeypatch.setattr(subprocess, "Popen", _fake_popen(calls))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("AUTO_RECALL", "false")
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path / "witness"))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"prompt": "whatever happens here", "session_id": "s"})),
        )

        rc = adapter.main()

        assert rc == 0
        assert len(calls) == 1
        argv = calls[0]["argv"]
        assert argv[:4] == [sys.executable, "-m", "athenaeum_witness.cli", "anchor"]
        assert "--dir" in argv
        kwargs = calls[0]["kwargs"]
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        # No error log -- the spawn itself did not fail.
        assert not (tmp_path / "witness_hook_errors.jsonl").exists()

    def test_not_due_spawns_nothing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, _context_mod = imported_adapter
        import athenaeum_witness.anchor_schedule as sched_mod

        calls: list[dict] = []
        monkeypatch.setattr(sched_mod, "_claim_periodic_anchor_slot", lambda *a, **k: False)
        monkeypatch.setattr(subprocess, "Popen", _fake_popen(calls))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("AUTO_RECALL", "false")
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path / "witness"))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"prompt": "whatever happens here", "session_id": "s"})),
        )

        rc = adapter.main()

        assert rc == 0
        assert calls == []

    def test_interval_zero_never_spawns_even_on_a_fresh_ledger(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        """Real (un-mocked) `claim_periodic_anchor_slot` -- a fresh ledger
        would otherwise be 'due immediately'; `anchor_interval_minutes: 0`
        (here, its hook-time env form) must still spawn nothing."""
        adapter, _context_mod = imported_adapter
        calls: list[dict] = []
        monkeypatch.setattr(subprocess, "Popen", _fake_popen(calls))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("AUTO_RECALL", "false")
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path / "witness"))
        monkeypatch.setenv("ATHENAEUM_WITNESS_ANCHOR_INTERVAL_MINUTES", "0")
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"prompt": "whatever happens here", "session_id": "s"})),
        )

        rc = adapter.main()

        assert rc == 0
        assert calls == []

    def test_interval_zero_never_asks_the_package(
        self,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        """athenaeum decides ``0`` itself (Sentry review on PR athenaeum#3709):
        the package's ``spawn_anchor_if_due`` is not called at all, so the
        setting keeps its meaning whatever the package does with ``0``."""
        import athenaeum_witness

        adapter, _context_mod = imported_adapter
        called: list[int] = []
        monkeypatch.setattr(
            athenaeum_witness.Ledger,
            "spawn_anchor_if_due",
            lambda self, interval: called.append(interval) or True,
        )
        monkeypatch.setenv("ATHENAEUM_WITNESS_ANCHOR_INTERVAL_MINUTES", "0")
        adapter._check_and_spawn_periodic_anchor()
        assert called == []
        monkeypatch.setenv("ATHENAEUM_WITNESS_ANCHOR_INTERVAL_MINUTES", "5")
        adapter._check_and_spawn_periodic_anchor()
        assert called == [5]

    def test_default_interval_spawns_on_a_real_fresh_ledger(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        """Real (un-mocked) guard, default interval: the FIRST turn ever on
        a fresh ledger has no prior anchor activity at all, so it is due
        immediately."""
        adapter, _context_mod = imported_adapter
        calls: list[dict] = []
        monkeypatch.setattr(subprocess, "Popen", _fake_popen(calls))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("AUTO_RECALL", "false")
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path / "witness"))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"prompt": "whatever happens here", "session_id": "s"})),
        )

        rc = adapter.main()

        assert rc == 0
        assert len(calls) == 1

    def test_two_turns_in_the_same_interval_spawn_at_most_one_process(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        """The concurrency AC, exercised with the REAL guard file: two
        `UserPromptSubmit` turns against the SAME witness ledger, close
        enough in time that neither's detached child has appended an
        `anchor` line yet, must spawn at most one process between them."""
        adapter, _context_mod = imported_adapter
        calls: list[dict] = []
        monkeypatch.setattr(subprocess, "Popen", _fake_popen(calls))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("AUTO_RECALL", "false")
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path / "witness"))

        for session_id in ("s1", "s2"):
            monkeypatch.setattr(
                sys,
                "stdin",
                io.StringIO(
                    json.dumps({"prompt": "whatever happens here", "session_id": session_id})
                ),
            )
            assert adapter.main() == 0

        assert len(calls) == 1

    def test_hook_never_waits_on_the_spawned_process(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        """Structural proof of zero added latency: `_FakeAnchorProcess`
        raises if `.wait()`/`.communicate()` is ever called on it. A clean
        `main()` return proves neither was."""
        adapter, _context_mod = imported_adapter
        import athenaeum_witness.anchor_schedule as sched_mod

        monkeypatch.setattr(sched_mod, "_claim_periodic_anchor_slot", lambda *a, **k: True)
        monkeypatch.setattr(subprocess, "Popen", _fake_popen([]))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("AUTO_RECALL", "false")
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path / "witness"))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"prompt": "whatever happens here", "session_id": "s"})),
        )

        # The assertion IS that this returns cleanly -- a `.wait()` call
        # inside the hook would raise AssertionError out of `main()`'s own
        # broad `except Exception` and silently show up as an error-log
        # line instead, so also check that no such line was written.
        rc = adapter.main()
        assert rc == 0
        assert not (tmp_path / "witness_hook_errors.jsonl").exists()


class TestHookBudgetSharing:
    """Issue athenaeum#2204 AC1/AC2: this adapter shares the ONE
    foreground budget ``session-start-recall.sh`` reads
    (``resolve_hook_budget_seconds``), enforced via ``_run_within_timeout``'s
    OS-level ``signal.alarm`` -- deliberately not a Python-side deadline
    computation, which this module's own AC2 guard above forbids as
    arithmetic.
    """

    def test_returns_fn_result_when_fast_enough(self, imported_adapter) -> None:
        adapter, _ = imported_adapter
        assert adapter._run_within_timeout(5, lambda: 42) == 42

    def test_raises_hook_timeout_exceeded_when_fn_overruns(self, imported_adapter) -> None:
        adapter, _ = imported_adapter
        with pytest.raises(adapter._HookTimeoutExceeded):
            adapter._run_within_timeout(1, time.sleep, 5)

    def test_hook_timeout_exceeded_is_not_swallowed_by_an_inner_except_exception(
        self, imported_adapter
    ) -> None:
        """Seer finding on this issue's own PR: ``_HookTimeoutExceeded``
        must survive a broad ``except Exception`` in whatever frame the
        alarm fires in -- exactly the shape :mod:`athenaeum.context`'s own
        best-effort vector/LLM legs use (``except Exception:  # vector leg
        is best-effort, never fatal``). A plain ``Exception`` subclass
        would be swallowed right there, and -- because the alarm is
        one-shot -- anything that ran afterward would then execute with no
        time bound left at all. Pins the fix (``BaseException``, not
        ``Exception``) directly rather than via a live chromadb/LLM
        integration test."""
        adapter, _ = imported_adapter

        def _slow_with_inner_catch() -> str:
            try:
                time.sleep(5)
                return "finished without timing out"
            except Exception:  # noqa: BLE001 -- mirrors context.py's own best-effort legs
                return "swallowed"

        with pytest.raises(adapter._HookTimeoutExceeded):
            adapter._run_within_timeout(1, _slow_with_inner_catch)

    def test_timeout_inside_context_llm_leg_reaches_the_outer_handler(
        self, imported_adapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Sentry finding on PR athenaeum#2278, against the REAL guarded block: the
        alarm fires while ``athenaeum.context._extract_terms`` is inside its
        own ``except Exception:  # LLM path is best-effort`` try. The
        timeout must propagate out of context.py to the caller, not be
        swallowed into the regex fallback."""
        adapter, context_mod = imported_adapter
        import athenaeum.query_topics as query_topics

        monkeypatch.setattr(query_topics, "extract_topics", lambda *a, **k: time.sleep(5))
        with pytest.raises(adapter._HookTimeoutExceeded):
            adapter._run_within_timeout(
                1,
                context_mod._extract_terms,
                "a prompt long enough to extract terms from",
                timeout=3.0,
                stopwords=frozenset(),
                config=None,
                use_llm=True,
            )

    def test_timeout_inside_context_vector_leg_reaches_the_outer_handler(
        self, imported_adapter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same, for ``_query_vector``'s ``except Exception:  # vector leg
        is best-effort`` block."""
        adapter, context_mod = imported_adapter
        import athenaeum.search as search_mod

        (tmp_path / "wiki-vectors").mkdir()
        monkeypatch.setattr(search_mod, "query_vector_index", lambda *a, **k: time.sleep(5))
        with pytest.raises(adapter._HookTimeoutExceeded):
            adapter._run_within_timeout(
                1,
                context_mod._query_vector,
                tmp_path,
                "query",
                n=3,
                exclude=frozenset(),
                conn=None,
                schema=None,
            )

    def test_timeout_inside_context_guarded_leg_records_step_timeout_via_main(
        self, imported_adapter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End to end: the REAL ``build_context_for_turn`` runs, the alarm
        fires inside context.py's guarded LLM leg, and ``main()``'s
        ``except _HookTimeoutExceeded`` still records ``step_timeout``."""
        adapter, _ = imported_adapter
        import athenaeum.query_topics as query_topics

        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        monkeypatch.setenv("ATHENAEUM_HOOK_BUDGET_SECONDS", "1")
        monkeypatch.setenv("SEARCH_BACKEND", "fts5")
        monkeypatch.setattr(query_topics, "extract_topics", lambda *a, **k: time.sleep(5))
        stdin_payload = json.dumps(
            {"prompt": "a prompt long enough to pass the length gate", "session_id": "s"}
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_payload))

        assert adapter.main() == 0

        from athenaeum.hook_status import read_latest_degradation

        latest = read_latest_degradation(cache_dir)
        assert latest is not None
        assert latest["event"] == "step_timeout"
        assert latest["hook"] == "user-prompt"

    def test_alarm_is_cancelled_after_a_successful_call(self, imported_adapter) -> None:
        """A prior call's alarm must never fire against unrelated LATER
        code -- ``_run_within_timeout``'s ``finally: signal.alarm(0)``
        must run even when *fn* finishes well before the deadline."""
        adapter, _ = imported_adapter
        assert adapter._run_within_timeout(1, lambda: "fast") == "fast"
        # If the alarm wasn't cancelled, this sleep would itself be
        # interrupted by a stale SIGALRM from the call above.
        time.sleep(1.2)

    def test_timeout_records_step_timeout_degradation(
        self, imported_adapter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End to end through ``main()``: a ``build_context_for_turn`` that
        overruns the budget records a ``step_timeout`` degradation and
        still returns 0 -- the fail-safe axis (AC3) extends to this new
        failure mode too."""
        adapter, context_mod = imported_adapter
        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        monkeypatch.setenv("ATHENAEUM_HOOK_BUDGET_SECONDS", "1")
        monkeypatch.setattr(context_mod, "build_context_for_turn", lambda *a, **k: time.sleep(5))
        stdin_payload = json.dumps(
            {"prompt": "a prompt long enough to pass the length gate", "session_id": "s"}
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_payload))

        rc = adapter.main()
        assert rc == 0

        from athenaeum.hook_status import read_latest_degradation

        latest = read_latest_degradation(cache_dir)
        assert latest is not None
        assert latest["event"] == "step_timeout"
        assert latest["hook"] == "user-prompt"


# ---------------------------------------------------------------------------
# Issue athenaeum#2371 -- the adapter must no-op when a non-Claude-Code host
# (Grok Build) invokes it, and that no-op must happen BEFORE `_witness_turn`.
# ---------------------------------------------------------------------------


def _grok_shaped_payload(*, with_prompt: bool) -> dict[str, object]:
    """The exact Grok ``UserPromptSubmit`` payload shape named in the
    issue's acceptance criteria, with camelCase keys Claude Code never
    emits."""
    payload: dict[str, object] = {
        "hookEventName": "UserPromptSubmit",
        "sessionId": "grok-session-1",
        "cwd": "/workspace/example",
        "workspaceRoot": "/workspace/example",
    }
    if with_prompt:
        payload["prompt"] = "a sufficiently long test prompt"
    return payload


class TestGrokHostGuardMain:
    """Counter-example this defeats: an adapter that treats Grok's hook
    invocation as an ordinary (if slightly malformed) Claude Code turn --
    writing a witness line, recording push telemetry, and/or appending to
    the shared ``unknown`` seen-file for a host it was never written for.
    """

    def _patched_recorders(
        self, monkeypatch: pytest.MonkeyPatch, context_mod: object
    ) -> dict[str, list]:
        """Patch the witness recorder, the push-telemetry recorder, and the
        seen-file appender -- the three AC-named side effects beyond
        stdout/exit-code -- each as its own spy, so a regression that
        reaches any ONE of them is caught independently rather than only
        via the end-state stdout check."""
        import athenaeum_witness as cc_mod

        calls: dict[str, list] = {"witness": [], "push": [], "seen": []}
        monkeypatch.setattr(
            cc_mod,
            "record_turn",
            lambda *a, **k: calls["witness"].append((a, k)),
            raising=False,
        )
        monkeypatch.setattr(
            context_mod,
            "record_context_push",
            lambda *a, **k: calls["push"].append((a, k)),
        )
        monkeypatch.setattr(
            context_mod, "_append_seen", lambda *a, **k: calls["seen"].append((a, k))
        )
        return calls

    def _assert_full_noop(
        self,
        rc: int,
        stdout: str,
        calls: dict[str, list],
        tmp_path: Path,
    ) -> None:
        assert rc == 0
        assert stdout == ""
        assert calls["witness"] == [], "witness recorder was called"
        assert calls["push"] == [], "push-telemetry recorder was called"
        assert calls["seen"] == [], "seen-file appender was called"
        assert not (tmp_path / "witness_hook_errors.jsonl").exists()

    def test_grok_env_var_noops_with_prompt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        adapter, context_mod = imported_adapter
        calls = self._patched_recorders(monkeypatch, context_mod)
        monkeypatch.setenv("GROK_HOOK_EVENT", "UserPromptSubmit")
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = adapter.main()

        self._assert_full_noop(rc, buf.getvalue(), calls, tmp_path)

    def test_grok_env_var_noops_without_prompt_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        adapter, context_mod = imported_adapter
        calls = self._patched_recorders(monkeypatch, context_mod)
        monkeypatch.setenv("GROK_HOOK_EVENT", "SessionStart")
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"sessionId": "grok-session-2"})))

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = adapter.main()

        self._assert_full_noop(rc, buf.getvalue(), calls, tmp_path)

    def test_grok_shaped_payload_noops_with_prompt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """No ``GROK_HOOK_EVENT`` set at all -- the payload shape alone must
        be enough to trigger the guard."""
        adapter, context_mod = imported_adapter
        calls = self._patched_recorders(monkeypatch, context_mod)
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps(_grok_shaped_payload(with_prompt=True))),
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = adapter.main()

        self._assert_full_noop(rc, buf.getvalue(), calls, tmp_path)

    def test_grok_shaped_payload_noops_without_prompt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        adapter, context_mod = imported_adapter
        calls = self._patched_recorders(monkeypatch, context_mod)
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps(_grok_shaped_payload(with_prompt=False))),
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = adapter.main()

        self._assert_full_noop(rc, buf.getvalue(), calls, tmp_path)

    def test_guard_runs_before_witness_turn_for_env_signal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """Ordering assertion, not an end-state one: patches `_witness_turn`
        itself to record whether it was reached at all. If the guard were
        moved to AFTER `_witness_turn` in `main()`, this call would still
        record a hit even though the end-state (no witness LINE written,
        since the call is faked) would look identical -- this is exactly
        the gap the brief warns a pure end-state test leaves open."""
        adapter, _context_mod = imported_adapter
        reached: list[bool] = []
        monkeypatch.setattr(adapter, "_witness_turn", lambda *a, **k: reached.append(True))
        monkeypatch.setenv("GROK_HOOK_EVENT", "UserPromptSubmit")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        assert reached == [], "_witness_turn was reached under a Grok payload"

    def test_guard_runs_before_witness_turn_for_payload_signal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """Same ordering claim as above, triggered purely by payload shape
        (no ``GROK_HOOK_EVENT``), and `_witness_turn` RAISES rather than
        just recording -- if the guard ran after it, `main()`'s own outer
        `except Exception` would swallow the raise and still return 0,
        which is exactly why this is paired with the record-based variant
        above rather than relied on alone."""
        adapter, _context_mod = imported_adapter

        def _boom(*a: object, **k: object) -> None:
            raise AssertionError("_witness_turn was reached under a Grok payload")

        monkeypatch.setattr(adapter, "_witness_turn", _boom)
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps(_grok_shaped_payload(with_prompt=True))),
        )

        rc = adapter.main()

        # If this is 0 with no error log, `_witness_turn` was never called
        # (the AssertionError, being a subclass of Exception, WOULD have
        # been swallowed by main()'s own broad except -- so this assertion
        # alone would not distinguish "never called" from "called and
        # swallowed". The companion record-based test above is what
        # actually tells those two apart; this test is the belt to that
        # test's braces, pinning that `_witness_turn` is not even reached
        # well enough that a raise inside it would be a surprise.)
        assert rc == 0

    def test_genuine_claude_payload_is_not_caught_by_the_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """Negative control: the adapter's OWN minimal payload shape
        (``{"prompt": ..., "session_id": ...}``, no camelCase keys, no
        ``GROK_HOOK_EVENT``) must NOT trip the guard -- this is the same
        shape every pre-existing test in this file already sends, so a
        guard that broke this would have broken the whole suite, but this
        test pins the claim directly against `_is_foreign_host_invocation`
        rather than only via the full `main()` round-trip."""
        adapter, _context_mod = imported_adapter
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        raw = json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
        assert adapter._is_foreign_host_invocation(raw) is False

    def test_malformed_payload_is_not_treated_as_foreign(
        self, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """A malformed/absent payload degrades to "not foreign" (the
        existing AC3 fail-safe path handles it from there) -- the guard
        itself must never raise on bad JSON."""
        adapter, _context_mod = imported_adapter
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        assert adapter._is_foreign_host_invocation("{not valid json") is False
        assert adapter._is_foreign_host_invocation("") is False


class TestGrokHostGuardSessionEnd:
    """Mirrors `TestGrokHostGuardMain` for `witness_session_end` and
    `witness_session_end_anchor` -- the issue's own instruction to mirror
    the guard there if `athenaeum session-end` is reachable from a Grok
    `SessionEnd` hook. It is: both `examples/claude-code/settings-snippet.json`
    and this module's own docstring describe wiring a `SessionEnd` hook
    command straight to `athenaeum session-end`, and Grok Build's hook
    loading is not scoped to `UserPromptSubmit`.

    Neither function takes a stdin payload (``athenaeum session-end`` is a
    plain argparse CLI command), so only the ``GROK_HOOK_EVENT``
    environment signal applies here.
    """

    def test_witness_session_end_noops_under_grok_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        adapter, _context_mod = imported_adapter
        import athenaeum_witness as cc_mod

        calls: list[object] = []
        monkeypatch.setattr(
            cc_mod, "close_session", lambda *a, **k: calls.append(True), raising=False
        )
        monkeypatch.setenv("GROK_HOOK_EVENT", "SessionEnd")
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        adapter.witness_session_end(tmp_path)

        assert calls == []
        assert not (tmp_path / "witness_hook_errors.jsonl").exists()

    def test_witness_session_end_anchor_noops_under_grok_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        adapter, _context_mod = imported_adapter
        sys.path.insert(0, SRC)
        try:
            from athenaeum import witness_anchor as anchor_mod
        finally:
            sys.path.remove(SRC)

        calls: list[object] = []
        monkeypatch.setattr(
            anchor_mod, "run_session_end_anchor", lambda *a, **k: calls.append(True)
        )
        monkeypatch.setenv("GROK_HOOK_EVENT", "SessionEnd")
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        adapter.witness_session_end_anchor(tmp_path)

        assert calls == []
        assert not (tmp_path / "witness_hook_errors.jsonl").exists()

    def test_witness_session_end_without_grok_env_runs_as_before(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """Negative control: with the ledger enabled and NO Grok signal,
        `witness_session_end` still reaches `session_close` -- proving the
        no-op above is the guard, not an unrelated break."""
        adapter, _context_mod = imported_adapter
        import athenaeum_witness as cc_mod

        calls: list[object] = []
        monkeypatch.setattr(
            cc_mod, "close_session", lambda *a, **k: calls.append(True), raising=False
        )
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        adapter.witness_session_end(tmp_path)

        assert calls == [True]


def _cursor_shaped_payload(*, marker_key: str, hook_event_name: str) -> dict[str, object]:
    """The Cursor ``UserPromptSubmit`` (``beforeSubmitPrompt``) payload shape
    named in issue athenaeum#2394's acceptance criteria, carrying exactly ONE
    of the two Cursor-specific marker keys (``cursor_version`` /
    ``conversation_id``) at a time -- AC2 requires each tested
    independently -- plus the given *hook_event_name*, so both Cursor's own
    spelling (``beforeSubmitPrompt``) and Claude Code's
    (``UserPromptSubmit``) can be exercised without that key itself ever
    acting as a discriminator (AC4; see ``TestCursorHostGuardMain``'s
    ``test_hook_event_name_alone_is_not_treated_as_foreign``).
    """
    payload: dict[str, object] = {
        "hook_event_name": hook_event_name,
        "generation_id": "g1",
        "workspace_roots": ["/tmp/w"],
        "prompt": "a sufficiently long test prompt",
    }
    if marker_key == "cursor_version":
        payload["cursor_version"] = "3.27.0"
    else:
        payload["conversation_id"] = "c1"
    return payload


class TestCursorHostGuardMain:
    """Mirrors ``TestGrokHostGuardMain`` for issue athenaeum#2394: Cursor
    loads Claude Code's own ``.claude/settings.json`` hook wiring (when its
    "Include Third-Party Plugins, Skills, and Other Configs" setting is on,
    which is on by default) and maps ``UserPromptSubmit`` to its own
    ``beforeSubmitPrompt`` event, per
    https://cursor.com/docs/reference/third-party-hooks and
    https://cursor.com/docs/hooks (both verified 2026-11-11). Counter-example
    this defeats: an adapter that treats a Cursor turn as an ordinary Claude
    Code one -- writing a witness line, recording push telemetry, and/or
    appending to the shared ``unknown`` seen-file for a host it was never
    written for.
    """

    def _patched_recorders(
        self, monkeypatch: pytest.MonkeyPatch, context_mod: object
    ) -> dict[str, list]:
        """Same three spies as ``TestGrokHostGuardMain._patched_recorders``
        -- duplicated rather than shared, matching this file's and this
        module's existing convention of duplicating small fixture-shaped
        helpers across independent guard-test classes rather than factoring
        them into shared state."""
        import athenaeum_witness as cc_mod

        calls: dict[str, list] = {"witness": [], "push": [], "seen": []}
        monkeypatch.setattr(
            cc_mod,
            "record_turn",
            lambda *a, **k: calls["witness"].append((a, k)),
            raising=False,
        )
        monkeypatch.setattr(
            context_mod,
            "record_context_push",
            lambda *a, **k: calls["push"].append((a, k)),
        )
        monkeypatch.setattr(
            context_mod, "_append_seen", lambda *a, **k: calls["seen"].append((a, k))
        )
        return calls

    def _assert_full_noop(
        self,
        rc: int,
        stdout: str,
        calls: dict[str, list],
        tmp_path: Path,
    ) -> None:
        assert rc == 0
        assert stdout == ""
        assert calls["witness"] == [], "witness recorder was called"
        assert calls["push"] == [], "push-telemetry recorder was called"
        assert calls["seen"] == [], "seen-file appender was called"
        assert not (tmp_path / "witness_hook_errors.jsonl").exists()

    def test_cursor_env_var_noops_with_prompt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """AC1: with ``CURSOR_VERSION`` set, a genuine-looking Claude Code
        payload still no-ops -- the env signal alone is enough, regardless
        of payload shape."""
        adapter, context_mod = imported_adapter
        calls = self._patched_recorders(monkeypatch, context_mod)
        monkeypatch.setenv("CURSOR_VERSION", "1.2.3")
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = adapter.main()

        self._assert_full_noop(rc, buf.getvalue(), calls, tmp_path)

    @pytest.mark.parametrize("marker_key", ["cursor_version", "conversation_id"])
    @pytest.mark.parametrize("hook_event_name", ["beforeSubmitPrompt", "UserPromptSubmit"])
    def test_cursor_shaped_payload_noops_without_cursor_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter,
        marker_key: str,
        hook_event_name: str,
    ) -> None:
        """AC2: a Cursor-shaped payload no-ops with NO ``CURSOR_VERSION`` in
        the environment at all -- the payload shape alone must be enough.
        Exercised with each of the two Cursor marker keys in isolation, and
        with both Cursor's own ``hook_event_name`` spelling
        (``beforeSubmitPrompt``) and Claude Code's (``UserPromptSubmit``),
        per the issue's explicit AC2 matrix."""
        adapter, context_mod = imported_adapter
        calls = self._patched_recorders(monkeypatch, context_mod)
        monkeypatch.delenv("CURSOR_VERSION", raising=False)
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps(
                    _cursor_shaped_payload(marker_key=marker_key, hook_event_name=hook_event_name)
                )
            ),
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = adapter.main()

        self._assert_full_noop(rc, buf.getvalue(), calls, tmp_path)

    def test_guard_runs_before_witness_turn_for_cursor_env_signal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """AC5: ordering assertion, not an end-state one -- mirrors
        ``TestGrokHostGuardMain.test_guard_runs_before_witness_turn_for_env_signal``.
        Patches ``_witness_turn`` to record whether it was reached at all;
        if the guard were moved to AFTER ``_witness_turn`` in ``main()``,
        this call would still record a hit even though the end-state (no
        witness LINE written, since the call is faked) would look
        identical."""
        adapter, _context_mod = imported_adapter
        reached: list[bool] = []
        monkeypatch.setattr(adapter, "_witness_turn", lambda *a, **k: reached.append(True))
        monkeypatch.setenv("CURSOR_VERSION", "1.2.3")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
            ),
        )

        rc = adapter.main()

        assert rc == 0
        assert reached == [], "_witness_turn was reached under a Cursor payload"

    def test_guard_runs_before_witness_turn_for_cursor_payload_signal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """AC5, payload-shape variant: same ordering claim, triggered purely
        by payload shape (no ``CURSOR_VERSION``), with ``_witness_turn``
        RAISING rather than just recording -- if the guard ran after it,
        ``main()``'s own outer ``except Exception`` would swallow the raise
        and still return 0, which is exactly why this is paired with the
        record-based variant above rather than relied on alone (mirrors
        ``TestGrokHostGuardMain.test_guard_runs_before_witness_turn_for_payload_signal``)."""
        adapter, _context_mod = imported_adapter

        def _boom(*a: object, **k: object) -> None:
            raise AssertionError("_witness_turn was reached under a Cursor payload")

        monkeypatch.setattr(adapter, "_witness_turn", _boom)
        monkeypatch.delenv("CURSOR_VERSION", raising=False)
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps(
                    _cursor_shaped_payload(
                        marker_key="cursor_version", hook_event_name="beforeSubmitPrompt"
                    )
                )
            ),
        )

        rc = adapter.main()

        assert rc == 0

    def test_hook_event_name_alone_is_not_treated_as_foreign(
        self, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """AC4: pins the rejected discriminator. A payload carrying ONLY
        ``hook_event_name`` -- no ``cursor_version``, no ``conversation_id``,
        no camelCase Grok keys, no env signal -- must NOT be treated as a
        foreign-host invocation. Cursor's own payload also carries
        ``hook_event_name`` (see the module docstring's "Foreign-host
        guard" section), so this key's mere presence is not, by itself,
        evidence of anything -- it is neither a Claude Code signal nor a
        foreign-host one."""
        adapter, _context_mod = imported_adapter
        monkeypatch.delenv("CURSOR_VERSION", raising=False)
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        raw = json.dumps({"hook_event_name": "UserPromptSubmit"})
        assert adapter._is_foreign_host_invocation(raw) is False

    def test_genuine_claude_payload_is_not_caught_by_the_cursor_guard(
        self, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """Negative control: the adapter's own minimal payload shape
        (``{"prompt": ..., "session_id": ...}``) must NOT trip the Cursor
        half of the guard either, mirroring
        ``TestGrokHostGuardMain.test_genuine_claude_payload_is_not_caught_by_the_guard``."""
        adapter, _context_mod = imported_adapter
        monkeypatch.delenv("CURSOR_VERSION", raising=False)
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        raw = json.dumps({"prompt": "a sufficiently long test prompt", "session_id": "s"})
        assert adapter._is_foreign_host_invocation(raw) is False


class TestCursorHostGuardSessionEnd:
    """Mirrors ``TestGrokHostGuardSessionEnd`` for issue athenaeum#2394's
    ``CURSOR_VERSION`` signal, satisfying AC6. Neither
    ``witness_session_end`` nor ``witness_session_end_anchor`` takes a
    stdin payload (``athenaeum session-end`` is a plain argparse CLI
    command), so only the environment signal applies here.
    """

    def test_witness_session_end_noops_under_cursor_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        adapter, _context_mod = imported_adapter
        import athenaeum_witness as cc_mod

        calls: list[object] = []
        monkeypatch.setattr(
            cc_mod, "close_session", lambda *a, **k: calls.append(True), raising=False
        )
        monkeypatch.setenv("CURSOR_VERSION", "1.2.3")
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        adapter.witness_session_end(tmp_path)

        assert calls == []
        assert not (tmp_path / "witness_hook_errors.jsonl").exists()

    def test_witness_session_end_anchor_noops_under_cursor_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        adapter, _context_mod = imported_adapter
        sys.path.insert(0, SRC)
        try:
            from athenaeum import witness_anchor as anchor_mod
        finally:
            sys.path.remove(SRC)

        calls: list[object] = []
        monkeypatch.setattr(
            anchor_mod, "run_session_end_anchor", lambda *a, **k: calls.append(True)
        )
        monkeypatch.setenv("CURSOR_VERSION", "1.2.3")
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        adapter.witness_session_end_anchor(tmp_path)

        assert calls == []
        assert not (tmp_path / "witness_hook_errors.jsonl").exists()

    def test_witness_session_end_without_cursor_env_runs_as_before(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported_adapter
    ) -> None:
        """Negative control: with the ledger enabled and NO Cursor signal,
        `witness_session_end` still reaches `session_close` -- proving the
        no-op above is the guard, not an unrelated break."""
        adapter, _context_mod = imported_adapter
        import athenaeum_witness as cc_mod

        calls: list[object] = []
        monkeypatch.setattr(
            cc_mod, "close_session", lambda *a, **k: calls.append(True), raising=False
        )
        monkeypatch.delenv("CURSOR_VERSION", raising=False)
        monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        adapter.witness_session_end(tmp_path)

        assert calls == [True]


# ---------------------------------------------------------------------------
# Issue athenaeum#3308 -- an unimportable athenaeum_witness is logged once
# per UTC day; other failures keep logging every call; no DeprecationWarning
# escapes the hook or receipt-sealer paths.
# ---------------------------------------------------------------------------


def _error_records(cache_dir: Path) -> list[dict]:
    path = cache_dir / "witness_hook_errors.jsonl"
    if not path.exists():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


class TestImportErrorLoggedOncePerUtcDay:
    """Counter-example this defeats: a missing ``athenaeum-witness`` that
    appends a line to the hook error log on EVERY prompt."""

    _RAW = json.dumps({"prompt": "whatever happens here", "session_id": "s"})

    def test_many_calls_on_one_utc_day_append_exactly_one_record(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, _context_mod = imported_adapter
        monkeypatch.setitem(sys.modules, "athenaeum_witness", None)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        for _ in range(5):
            adapter._witness_turn(tmp_path, self._RAW)

        records = _error_records(tmp_path)
        assert len(records) == 1
        assert records[0]["error"] in {"ImportError", "ModuleNotFoundError"}
        assert records[0]["import_error"] is True

    def test_a_call_on_the_next_utc_day_appends_a_second_record(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, _context_mod = imported_adapter
        monkeypatch.setitem(sys.modules, "athenaeum_witness", None)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        adapter._witness_turn(tmp_path, self._RAW)
        adapter._witness_turn(tmp_path, self._RAW)
        assert len(_error_records(tmp_path)) == 1

        real_datetime = adapter.datetime

        class _Tomorrow(real_datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[no-untyped-def]
                return real_datetime.now(tz) + timedelta(days=1)

        monkeypatch.setattr(adapter, "datetime", _Tomorrow)
        adapter._witness_turn(tmp_path, self._RAW)
        adapter._witness_turn(tmp_path, self._RAW)

        records = _error_records(tmp_path)
        assert len(records) == 2
        assert records[0]["ts"][:10] != records[1]["ts"][:10]
        assert all(r["import_error"] is True for r in records)

    def test_a_non_import_exception_is_still_logged_on_every_call(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        import athenaeum_witness

        adapter, _context_mod = imported_adapter

        def _boom(*_a: object, **_k: object) -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr(athenaeum_witness, "record_turn", _boom, raising=False)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        for _ in range(3):
            adapter._witness_turn(tmp_path, self._RAW)

        records = _error_records(tmp_path)
        assert len(records) == 3
        assert all(r["error"] == "RuntimeError" for r in records)
        assert all("import_error" not in r for r in records)


class TestNoDeprecationWarningFromAthenaeumWitness:
    """athenaeum#3308: the hook path and the receipt-sealer path must not
    raise a ``DeprecationWarning`` from the witness package."""

    def test_hook_path_raises_no_deprecation_warning(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        import athenaeum_witness.api as witness_api

        adapter, _context_mod = imported_adapter
        spawned: list[object] = []
        monkeypatch.setattr(witness_api, "_spawn_detached", lambda argv: spawned.append(argv))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path / "witness"))
        raw = json.dumps({"prompt": "whatever happens here", "session_id": "s"})

        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            adapter._witness_turn(tmp_path, raw)

        # A DeprecationWarning raised inside the hook would be swallowed into
        # the error log, so the log being absent is the real assertion.
        assert _error_records(tmp_path) == []
        assert len(spawned) == 1

    def test_receipt_sealer_anchor_raises_no_deprecation_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.receipt_sealers import AnchorMethod

        digest = "sha256:" + "ab" * 32

        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            try:
                from opentimestamps.calendar import RemoteCalendar
            except ImportError:  # the library absent degrades to a "failed" record
                pass
            else:

                def _no_network(*_a: object, **_k: object) -> None:
                    raise OSError("network stubbed")

                monkeypatch.setattr(RemoteCalendar, "submit", _no_network)
            local = AnchorMethod("local-clock").anchor(digest, "subject-a", timeout=1.0)
            ots = AnchorMethod("opentimestamps", calendars=("https://calendar.invalid",)).anchor(
                digest, "subject-b", timeout=1.0
            )

        assert local["status"] == "complete"
        assert ots["status"] == "failed"


class TestHookErrorLineNamesStepAndErrno:
    """athenaeum#4357: a line says which step failed and, for an OSError, the
    symbolic errno -- and never anything from the exception message."""

    @pytest.mark.parametrize(
        ("fail_at", "step"),
        [("record_turn", "record-turn"), ("anchor", "periodic-anchor")],
    )
    def test_turn_step_is_the_one_that_failed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
        fail_at: str,
        step: str,
    ) -> None:
        adapter, _context_mod = imported_adapter

        def boom(*args: object) -> None:
            raise OSError(errno.ENOSPC, "disk full")

        fake = SimpleNamespace(record_turn=boom if fail_at == "record_turn" else lambda *a: None)
        monkeypatch.setitem(sys.modules, "athenaeum_witness", fake)
        monkeypatch.setattr(adapter, "_check_and_spawn_periodic_anchor", boom)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        adapter._witness_turn(tmp_path, "{}")

        (record,) = _error_records(tmp_path)
        assert (record["error"], record["errno"], record["step"]) == ("OSError", "ENOSPC", step)

    def test_session_close_and_session_anchor_steps(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        imported_adapter: tuple[object, object],
    ) -> None:
        adapter, _context_mod = imported_adapter
        from athenaeum import witness_anchor, witness_attestation

        def boom(*args: object) -> None:
            raise OSError(errno.EMFILE, "too many")

        monkeypatch.setitem(sys.modules, "athenaeum_witness", SimpleNamespace(close_session=boom))
        monkeypatch.setattr(witness_anchor, "run_session_end_anchor", boom)
        monkeypatch.setattr(witness_attestation, "resolve_default_witness_dir", lambda: tmp_path)
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "true")

        adapter.witness_session_end(tmp_path)
        adapter.witness_session_end_anchor(tmp_path)

        assert [(r["step"], r["errno"]) for r in _error_records(tmp_path)] == [
            ("session-close", "EMFILE"),
            ("session-anchor", "EMFILE"),
        ]

    def test_line_holds_nothing_from_the_exception_message(
        self, tmp_path: Path, imported_adapter: tuple[object, object]
    ) -> None:
        adapter, _context_mod = imported_adapter
        secrets = (
            "private message words",
            "/srv/example/knowledge/wiki/page.md",
            "0f8fad5b-d9cb-469f-a165-70867728950e",
            "please email jordan@example.com about the merger",
        )
        message = " | ".join(secrets)

        for exc in (
            RuntimeError(message),
            OSError(errno.ENOENT, message, secrets[1]),
            OSError(message),
            OSError(message, message),
        ):
            adapter._log_witness_error(tmp_path, exc, "record-turn")

        raw = (tmp_path / "witness_hook_errors.jsonl").read_text(encoding="utf-8")
        assert len(raw.splitlines()) == 4
        for secret in secrets:
            assert secret not in raw

    @pytest.mark.parametrize(
        "exc",
        [OSError("no number"), OSError(999999, "unknown number"), OSError("text", "text")],
    )
    def test_errno_without_a_name_is_still_logged(
        self, tmp_path: Path, imported_adapter: tuple[object, object], exc: OSError
    ) -> None:
        adapter, _context_mod = imported_adapter

        adapter._log_witness_error(tmp_path, exc, "record-turn")

        (record,) = _error_records(tmp_path)
        assert record["errno"] == "unknown"

    def test_unlisted_step_is_written_as_unknown(
        self, tmp_path: Path, imported_adapter: tuple[object, object]
    ) -> None:
        adapter, _context_mod = imported_adapter

        adapter._log_witness_error(tmp_path, RuntimeError("x"), "/srv/example/secret")

        (record,) = _error_records(tmp_path)
        assert record["step"] == "unknown"
        assert "errno" not in record
