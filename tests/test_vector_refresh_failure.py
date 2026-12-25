# SPDX-License-Identifier: Apache-2.0
"""A failed vector refresh or query is visible, and a failed refresh is retried.

The embedder is the offline stub ``tests/conftest.py`` installs, so nothing here
downloads a model; a failure is made by having that stub raise.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum import claude_code_adapter, cli, doctor, hook_status, search
from athenaeum import claude_code_lifecycle as lc
from athenaeum.status import status
from athenaeum.storage import facade_for
from tests.offline_embeddings import OfflineONNXMiniLMStub

pytest.importorskip("chromadb", exc_type=ImportError)

REPO = Path(__file__).resolve().parent.parent
SESSION_START = REPO / "examples" / "claude-code" / "session-start-recall.sh"


def _page(root: Path, name: str, body: str) -> Path:
    page = root / "wiki" / f"{name}.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(f"---\nname: {name}\n---\n\n{body}\n", encoding="utf-8")
    return page


def _build(root: Path, cache: Path) -> int:
    return search.build_vector_index(facade_for(root), cache)


def _documents(cache: Path) -> str:
    db = sqlite3.connect(cache / "wiki-vectors" / "chroma.sqlite3")
    try:
        rows = db.execute(
            "SELECT string_value FROM embedding_metadata WHERE key = 'chroma:document'"
        ).fetchall()
    finally:
        db.close()
    return "\n".join(r[0] for r in rows)


def _break_embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("model download refused")

    monkeypatch.setattr(OfflineONNXMiniLMStub, "__call__", refuse)


def _forget_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each real hook run is a new process."""
    monkeypatch.setattr(hook_status, "_failed_this_process", set(), raising=False)


@pytest.fixture(autouse=True)
def _new_process(monkeypatch: pytest.MonkeyPatch) -> None:
    _forget_this_process(monkeypatch)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    knowledge = tmp_path / "knowledge"
    _page(knowledge, "sabbatical-policy", "Sabbatical leave is four weeks.")
    _page(knowledge, "training-budget", "Training budget for courses.")
    return knowledge


@pytest.fixture
def cache(_isolate_cache_dir: Path) -> Path:
    return _isolate_cache_dir


def test_failed_refresh_keeps_the_old_entry_and_is_reported(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build(root, cache)
    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")
    with monkeypatch.context() as broken:
        _break_embedder(broken)
        with pytest.raises(ConnectionError):
            _build(root, cache)

    assert "four weeks" in _documents(cache)
    assert search.vector_refresh_needed(cache, newest_source_mtime=0)
    finding = doctor.check_vector_health(cache)
    assert finding.status == "warn" and "ConnectionError" in finding.detail
    # A later, unrelated hook event must not hide it.
    hook_status.record_degradation(cache, "session-start", "no_api_key")
    assert status(facade_for(root))["hook_degradation"]["event"] == "vector_refresh_failed"

    _build(root, cache)
    assert "six weeks" in _documents(cache)
    assert not search.vector_refresh_needed(cache, newest_source_mtime=0)
    assert doctor.check_vector_health(cache).status == "ok"


def test_reverting_after_a_failed_refresh_loses_no_page(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build(root, cache)
    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")
    with monkeypatch.context() as broken:
        _break_embedder(broken)
        with pytest.raises(ConnectionError):
            _build(root, cache)
    _page(root, "sabbatical-policy", "Sabbatical leave is four weeks.")

    _build(root, cache)

    assert "four weeks" in _documents(cache)


def test_freshness_follows_the_successful_build_record(root: Path, cache: Path) -> None:
    assert search.vector_refresh_needed(cache, newest_source_mtime=0)
    _build(root, cache)
    now = int(time.time())
    assert not search.vector_refresh_needed(cache, newest_source_mtime=now - 60)
    assert search.vector_refresh_needed(cache, newest_source_mtime=now + 60)
    # Touching the index files says nothing about whether a build succeeded.
    (cache / "vector-manifest.json").unlink()
    assert search.vector_refresh_needed(cache, newest_source_mtime=0)


def test_rebuild_worker_clears_a_failure_left_by_a_reverted_edit(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a revert the index matches the pages, so a clean ``session-end``
    reindexes nothing; the worker must still settle the failed refresh."""

    def in_process(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "session-end" in argv:  # ran cleanly, found nothing to reindex
            return subprocess.CompletedProcess(argv, 0, '{"reindexed": false}', "")
        start = argv.index("reindex")
        return subprocess.CompletedProcess(argv, cli.main(argv[start:]), "", "")

    (root / "athenaeum.yaml").write_text("search_backend: vector\n", encoding="utf-8")
    _build(root, cache)
    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")
    with monkeypatch.context() as broken:
        _break_embedder(broken)
        with pytest.raises(ConnectionError):
            _build(root, cache)
    _page(root, "sabbatical-policy", "Sabbatical leave is four weeks.")
    worker = lc.Rebuild(
        force=False,
        session="",
        references_session="",
        store=facade_for(root),
        cache_dir=cache,
        runner=in_process,
    )
    monkeypatch.setattr(worker, "backend", lambda: "vector")

    assert hook_status.unresolved_vector_failures(cache)

    assert worker.execute() == 0

    assert hook_status.unresolved_vector_failures(cache) == []


def test_an_earlier_query_failure_is_not_announced_on_a_healthy_turn(
    root: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("ANTHROPIC_API_KEY", "GROK_HOOK_EVENT", "CURSOR_VERSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(root))
    monkeypatch.setenv("SEARCH_BACKEND", "vector")
    search.build_fts5_index(facade_for(root), cache)
    _build(root, cache)
    # Another process (an MCP recall, an earlier prompt) recorded this.
    hook_status.record_degradation(cache, "vector-index", "vector_query_failed", "OSError")
    _forget_this_process(monkeypatch)

    turn = _hook_turn(monkeypatch, capsys, "a-later-session")

    assert "sabbatical-policy" in turn
    assert "Semantic recall failed" not in turn
    assert doctor.check_vector_health(cache).status == "warn"


def test_a_repeating_failure_writes_one_row(cache: Path) -> None:
    for _ in range(3):
        hook_status.record_degradation(cache, "vector-index", "vector_query_failed", "OSError")

    assert len((cache / "hook_degradation.jsonl").read_text().splitlines()) == 1


def test_rebuild_worker_retries_an_unresolved_vector_failure(
    root: Path, cache: Path
) -> None:
    _build(root, cache)
    old = time.time() - 3600
    for page in (root / "wiki").glob("*.md"):
        os.utime(page, (old, old))
    rebuild = lc.Rebuild(
        force=False,
        session="",
        references_session="",
        store=facade_for(root),
        cache_dir=cache,
    )
    stamp = lc._cache_path("rebuild_stamp", cache)
    Path(str(stamp)).write_text("done\n")
    assert not rebuild.change_gate("vector")

    hook_status.record_degradation(cache, "vector-index", "vector_refresh_failed")

    assert rebuild.change_gate("vector")


def _hook_turn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], session: str
) -> str:
    payload = json.dumps({"prompt": "how long is sabbatical leave", "session_id": session})
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert claude_code_adapter.main([]) == 0
    out = capsys.readouterr().out
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


def test_vector_query_error_keeps_keyword_results_and_says_so_once(
    root: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("ANTHROPIC_API_KEY", "GROK_HOOK_EVENT", "CURSOR_VERSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(root))
    monkeypatch.setenv("SEARCH_BACKEND", "vector")
    search.build_fts5_index(facade_for(root), cache)
    _build(root, cache)
    # A keyless session start records this last; it must not mask the failure.
    hook_status.record_degradation(cache, "session-start", "no_api_key")
    _break_embedder(monkeypatch)

    first = _hook_turn(monkeypatch, capsys, "one-session")
    second = _hook_turn(monkeypatch, capsys, "one-session")

    assert "sabbatical-policy" in first
    assert first.count("Semantic recall failed") == 1
    assert "Semantic recall failed" not in second
    assert doctor.check_vector_health(cache).status == "warn"
    assert status(facade_for(root))["hook_degradation"]["event"] == "vector_query_failed"


def test_a_collection_that_cannot_be_opened_is_recorded(
    root: Path, cache: Path
) -> None:
    _build(root, cache)
    shutil.rmtree(cache / "wiki-vectors")
    (cache / "wiki-vectors").mkdir()

    assert search.query_vector_index("sabbatical", cache) == []

    assert doctor.check_vector_health(cache).status == "warn"


def test_session_start_hook_retries_a_failed_refresh(tmp_path: Path, root: Path) -> None:
    """Edit a page, fail the background build, restore the model, start again."""
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    wrapper = tmp_path / "offline-python"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(f"""\
            import os, sys
            sys.path[:0] = [{str(REPO / "src")!r}, {str(REPO)!r}]
            code, args = sys.argv[2], sys.argv[3:]
            if "build_vector_index" in code:
                import chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 as onnx
                from tests.offline_embeddings import OfflineONNXMiniLMStub as Stub
                if os.environ.get("FAIL_EMBEDDING"):
                    def refuse(*a, **k):
                        raise ConnectionError("model download refused")
                    Stub.__call__ = refuse
                onnx.ONNXMiniLM_L6_V2 = Stub
            sys.argv = ["-c", *args]
            exec(compile(code, "<hook>", "exec"), {{"__name__": "__main__"}})
            """),
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    home = tmp_path / "hook_home"
    home.mkdir()
    cache = home / ".cache" / "athenaeum"
    env = {
        "HOME": str(home),
        "ATHENAEUM_CACHE_DIR": str(cache),
        "PATH": os.environ.get("PATH", ""),
        "KNOWLEDGE_ROOT": str(root),
        "ATHENAEUM_SRC": str(REPO),
        "ATHENAEUM_PYTHON": str(wrapper),
        "ATHENAEUM_HOOK_BUDGET_SECONDS": "60",
        "ATHENAEUM_TEST_NO_AUTOFORK": "1",
    }

    def session_start(**extra: str) -> str:
        outputs = []
        for args in ([], ["--run-background-build"]):
            result = subprocess.run(
                ["bash", str(SESSION_START), *args],
                env={**env, **extra},
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert result.returncode == 0, result.stderr
            outputs.append(result.stderr)
        return outputs[0]

    session_start()
    assert "four weeks" in _documents(cache)
    time.sleep(1.1)
    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")
    session_start(FAIL_EMBEDDING="1")
    assert "six weeks" not in _documents(cache)

    restored = session_start()

    assert "six weeks" in _documents(cache), (cache / "rebuild.log").read_text()
    assert "last vector index refresh failed" in restored
    assert "Vector index fresh" in session_start()


@pytest.mark.parametrize(("installed", "status_"), [(False, "ok"), (True, "warn")])
def test_only_an_installed_chromadb_that_fails_to_import_is_a_failure(
    cache: Path, monkeypatch: pytest.MonkeyPatch, installed: bool, status_: str
) -> None:
    spec = object() if installed else None
    monkeypatch.setattr(search.importlib.util, "find_spec", lambda _name: spec)

    search._record_vector_failure(cache, "vector_query_failed", ImportError("broken"))

    assert doctor.check_vector_health(cache).status == status_
