# SPDX-License-Identifier: Apache-2.0
"""A failed vector refresh or query is visible, and a failed refresh is retried.

The embedder is the offline stub ``tests/conftest.py`` installs, so nothing here
downloads a model; a failure is made by having that stub raise.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import claude_code_adapter, cli, doctor, hook_status, search
from athenaeum import claude_code_lifecycle as lc
from athenaeum.status import status
from athenaeum.storage import facade_for, local
from tests.offline_embeddings import OfflineONNXMiniLMStub

pytest.importorskip("chromadb", exc_type=ImportError)
from chromadb.api.models.Collection import Collection

from tests.environ_support import child_environ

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


def _indexed_hash(cache: Path, name: str) -> str | None:
    manifest = json.loads((cache / "vector-manifest.json").read_text())
    return manifest["hashes"].get(name)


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


def test_failed_refresh_marks_the_page_unindexed_and_is_reported(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build(root, cache)
    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")
    with monkeypatch.context() as broken:
        _break_embedder(broken)
        with pytest.raises(ConnectionError):
            _build(root, cache)

    # The old entry is gone and the manifest says so; keyword recall still
    # has the page.
    assert "weeks" not in _documents(cache)
    assert _indexed_hash(cache, "sabbatical-policy.md") == ""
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
    search.build_fts5_index(facade_for(root), cache)  # as every refresh does (athenaeum#4418)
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
            if os.environ.get("OLD_PACKAGE") and "vector_refresh_needed" in code:
                import athenaeum.search
                del athenaeum.search.vector_refresh_needed
            if "refresh_search_indexes" in code:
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
        # This tree's package for every hook process, whatever is installed.
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(REPO / "src"), os.environ.get("PYTHONPATH", "")])
        ),
        "ATHENAEUM_PYTHON": str(wrapper),
        "ATHENAEUM_HOOK_BUDGET_SECONDS": "60",
        "ATHENAEUM_TEST_NO_AUTOFORK": "1",
    }

    def session_start(**extra: str) -> str:
        outputs = []
        for args in ([], ["--run-background-build"]):
            result = subprocess.run(
                ["bash", str(SESSION_START), *args],
                env=child_environ({**env, **extra}),
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert result.returncode == 0, result.stderr
            outputs.append(result.stderr)
        return outputs[0]

    session_start()
    assert "four weeks" in _documents(cache)
    # An installed package without the new check: judged by file times, quietly.
    older = session_start(OLD_PACKAGE="1")
    assert "Traceback" not in older and "Vector index fresh" in older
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


#: Where the audit hook puts opened paths while a test is listening. An audit
#: hook sees every open without replacing any file function, and cannot be
#: removed, so it is added once and left idle.
_listeners: list[list[str]] = []


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if event == "open" and _listeners:
        _listeners[-1].append(str(args[0]))


sys.addaudithook(_audit)


@contextlib.contextmanager
def _opened_files() -> Iterator[list[str]]:
    seen: list[str] = []
    _listeners.append(seen)
    try:
        yield seen
    finally:
        _listeners.pop()


def _later(row_event: str, hours: int, cache: Path) -> None:
    """Age one standing failure by *hours*."""
    path = cache / "vector-failures.json"
    state = json.loads(path.read_text())
    then = datetime.now(timezone.utc) - timedelta(hours=hours)
    state[row_event]["ts"] = state[row_event]["logged_at"] = then.isoformat()
    path.write_text(json.dumps(state))


def _events(cache: Path) -> list[str]:
    return [r["event"] for r in hook_status.unresolved_vector_failures(cache)]


def test_refresh_marks_then_deletes_then_adds_and_never_upserts(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The offline embedder cannot reproduce what another write order costs in a
    real HNSW index, so the order itself is pinned: ``add`` embeds, after the
    delete."""
    _build(root, cache)
    calls: list[tuple[str, str, bool]] = []
    real_add, real_delete = Collection.add, Collection.delete

    def add(self: Any, *args: Any, **kwargs: Any) -> Any:
        precomputed = kwargs.get("embeddings") is not None
        calls.append(("add", _indexed_hash(cache, "sabbatical-policy.md"), precomputed))
        return real_add(self, *args, **kwargs)

    def delete(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(("delete", _indexed_hash(cache, "sabbatical-policy.md"), False))
        return real_delete(self, *args, **kwargs)

    monkeypatch.setattr(Collection, "add", add)
    monkeypatch.setattr(Collection, "delete", delete)
    monkeypatch.setattr(Collection, "upsert", lambda *a, **k: pytest.fail("upsert"))
    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")

    _build(root, cache)

    assert calls == [("delete", "", False), ("add", "", False)]


def test_incremental_rounds_answer_like_a_fresh_build(root: Path, cache: Path) -> None:
    for n in range(12):
        _page(root, f"page-{n}", f"Topic {n} covers budget line {n}.")
    _build(root, cache)
    for round_ in range(4):
        for n in range(round_, 12, 3):
            _page(root, f"page-{n}", f"Topic {n} revision {round_} covers leave.")
        _build(root, cache)
    fresh = cache.parent / "fresh"
    search.build_vector_index(facade_for(root), fresh)

    for query in ("budget line", "leave revision", "sabbatical", "topic 7"):
        got, want = (
            search.query_vector_index(query, c, n=10) for c in (cache, fresh)
        )
        assert [(h[0], round(h[2], 4)) for h in got] == [
            (h[0], round(h[2], 4)) for h in want
        ]


def test_an_unwritable_marker_keeps_the_hook_quiet(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook_status.record_degradation(cache, "vector-index", "vector_query_failed", "OSError")
    hook_status.record_degradation(cache, "vector-index", "vector_refresh_failed")
    real_area = local.area

    class ReadOnly:
        def __init__(self, inner: Any) -> None:
            self.present = inner.present

        def put(self, *_a: Any, **_k: Any) -> None:
            raise PermissionError("read-only")

    monkeypatch.setattr(local, "area", lambda *a, **k: ReadOnly(real_area(*a, **k)))

    assert hook_status.maybe_query_failure_notice(cache, "s") is None
    assert hook_status.maybe_session_notice(cache, "s") is None


@pytest.mark.parametrize("query_age_hours", [1, 25])
def test_status_and_doctor_agree_on_what_is_unresolved(
    root: Path, cache: Path, query_age_hours: int
) -> None:
    hook_status.record_degradation(cache, "session-start", "no_api_key")
    hook_status.record_degradation(cache, "vector-index", "vector_query_failed", "OSError")
    _later("vector_query_failed", query_age_hours, cache)
    standing = query_age_hours < 24

    event = status(facade_for(root))["hook_degradation"]["event"]
    assert event == ("vector_query_failed" if standing else "no_api_key")
    assert doctor.check_vector_health(cache).status == ("warn" if standing else "ok")

    _build(root, cache)  # a successful reindex clears it for both
    assert status(facade_for(root))["hook_degradation"]["event"] == "no_api_key"
    assert doctor.check_vector_health(cache).status == "ok"


def test_a_refresh_failure_does_not_expire_and_is_listed_first(
    root: Path, cache: Path
) -> None:
    hook_status.record_degradation(cache, "vector-index", "vector_refresh_failed")
    _later("vector_refresh_failed", 48, cache)
    hook_status.record_degradation(cache, "vector-index", "vector_query_failed", "OSError")

    assert _events(cache) == ["vector_refresh_failed", "vector_query_failed"]
    detail = doctor.check_vector_health(cache).detail
    assert "vector_refresh_failed" in detail and "vector_query_failed" in detail
    row = status(facade_for(root))["hook_degradation"]
    assert row["event"] == "vector_refresh_failed"


def test_the_prompt_path_never_reads_the_manifest(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even with an old, since-resolved vector row in a long ledger."""
    hook_status.record_degradation(cache, "vector-index", "vector_refresh_failed")
    _build(root, cache)
    for _ in range(2000):
        hook_status.record_degradation(cache, "session-start", "no_api_key")
    scanned: list[int] = []
    real_reversed = local.Ledger.iter_reversed

    def counting(self: Any, **kwargs: Any) -> Any:
        for row in real_reversed(self, **kwargs):
            scanned.append(1)
            yield row

    monkeypatch.setattr(local.Ledger, "iter_reversed", counting)
    monkeypatch.setattr(local.Ledger, "read", lambda *a, **k: pytest.fail("full read"))

    with _opened_files() as read:
        notice = hook_status.maybe_session_notice(cache, "s")

    assert "ANTHROPIC_API_KEY" in (notice or "")

    assert any(p.endswith("hook_degradation.jsonl") for p in read)  # counting works
    assert not [p for p in read if "vector-manifest" in p]
    assert len(scanned) == 1


def test_only_the_exception_class_is_recorded(cache: Path) -> None:
    secret = "sk-secret-token-in-a-message"

    search._record_vector_failure(cache, "vector_query_failed", ValueError(secret))

    written = "".join(p.read_text() for p in cache.glob("*") if p.is_file())
    assert "ValueError" in written and secret not in written


def test_each_failure_is_announced_once_per_session_in_its_own_slot(
    cache: Path,
) -> None:
    hook_status.record_degradation(cache, "session-start", "no_api_key")
    hook_status.record_degradation(cache, "vector-index", "vector_refresh_failed")

    first = hook_status.maybe_session_notice(cache, "one") or ""
    assert "ANTHROPIC_API_KEY" in first and "index refresh failed" in first
    assert hook_status.maybe_session_notice(cache, "one") is None
    assert "index refresh failed" in (hook_status.maybe_session_notice(cache, "two") or "")

    for session in ("one", "two"):
        hook_status.record_degradation(cache, "vector-index", "vector_query_failed")
        assert hook_status.maybe_query_failure_notice(cache, session), session
    hook_status.record_degradation(cache, "vector-index", "vector_query_failed")
    assert hook_status.maybe_query_failure_notice(cache, "one") is None


def test_a_different_or_stale_failure_adds_a_row(cache: Path) -> None:
    def rows() -> int:
        return len((cache / "hook_degradation.jsonl").read_text().splitlines())

    hook_status.record_degradation(cache, "vector-index", "vector_query_failed", "OSError")
    hook_status.record_degradation(cache, "vector-index", "vector_query_failed", "KeyError")
    assert rows() == 2
    _later("vector_query_failed", 2, cache)
    hook_status.record_degradation(cache, "vector-index", "vector_query_failed", "KeyError")
    assert rows() == 3


def test_a_query_failure_is_raised_and_recorded(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build(root, cache)
    _break_embedder(monkeypatch)

    with pytest.raises(ConnectionError):
        search.query_vector_index("sabbatical", cache)

    assert _events(cache) == ["vector_query_failed"]


def test_a_query_with_an_unimportable_chromadb_is_recorded(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search.build_fts5_index(facade_for(root), cache)

    def broken(_self: Any) -> Any:
        raise ImportError("installed but broken")

    monkeypatch.setattr(search.VectorBackend, "_get_chromadb", broken)

    search.query_vector_index("sabbatical", cache)

    assert _events(cache) == ["vector_query_failed"]


def test_an_as_of_build_records_no_build_time(root: Path, cache: Path) -> None:
    search.build_vector_index(facade_for(root), cache, as_of=date(2026, 1, 1))

    assert hook_status.vector_built_at(cache) is None


def test_lifecycle_freshness_follows_the_build_record(root: Path, cache: Path) -> None:
    (cache / "wiki-vectors").mkdir(parents=True)
    notes = lc.index_freshness(facade_for(root), cache, "vector")
    assert "[Knowledge] No successful index build is on record." in notes
    shutil.rmtree(cache / "wiki-vectors")

    _build(root, cache)
    built = hook_status.vector_built_at(cache)
    assert built is not None and lc._index_mtime("vector", cache) == int(built)
    manifest = cache / "vector-manifest.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "built_at": 5}))
    assert lc._index_mtime("vector", cache) == 5

    hook_status.record_degradation(cache, "vector-index", "vector_refresh_failed")
    notes = lc.index_freshness(facade_for(root), cache, "vector")
    assert any("last vector index refresh failed" in n for n in notes)


def test_an_unrecorded_build_is_not_repeated_until_pages_change(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_a: Any, **_k: Any) -> None:
        raise PermissionError("manifest is not writable")

    with monkeypatch.context() as broken:
        broken.setattr(search, "_write_manifest", refuse)
        assert _build(root, cache) == 2  # the index is built all the same

    now = int(time.time())
    assert not search.vector_refresh_needed(cache, newest_source_mtime=now - 60)
    assert search.vector_refresh_needed(cache, newest_source_mtime=now + 60)
    assert not lc._refresh_failed(cache)
    assert doctor.check_vector_health(cache).status == "warn"

    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")
    _build(root, cache)
    assert "six weeks" in _documents(cache) and _events(cache) == []


def test_a_write_failing_after_the_delete_loses_no_page(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old entry is already gone when ``add`` fails, and reverting the edit
    makes its hash match again: only a full rebuild brings the page back."""
    _build(root, cache)
    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")

    def refuse(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(Collection, "add", refuse)
        with pytest.raises(OSError):
            _build(root, cache)
    _page(root, "sabbatical-policy", "Sabbatical leave is four weeks.")

    _build(root, cache)

    assert "four weeks" in _documents(cache)
    assert _events(cache) == []


def test_a_failed_add_redoes_only_the_pages_it_was_writing(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build(root, cache)
    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")

    def refuse(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(Collection, "add", refuse)
        with pytest.raises(OSError):
            _build(root, cache)
    written: list[str] = []
    real_add = Collection.add

    def add(self: Any, *args: Any, **kwargs: Any) -> Any:
        written.extend(kwargs["ids"])
        return real_add(self, *args, **kwargs)

    monkeypatch.setattr(Collection, "add", add)
    _build(root, cache)

    assert written == ["sabbatical-policy.md"]
    assert "six weeks" in _documents(cache)


def test_a_build_killed_between_delete_and_add_survives_a_revert(
    root: Path, cache: Path
) -> None:
    _build(root, cache)
    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")
    killed = textwrap.dedent(f"""\
        import os, sys
        sys.path[:0] = [{str(REPO / "src")!r}, {str(REPO)!r}]
        import chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 as onnx
        from chromadb.api.models.Collection import Collection
        from tests.offline_embeddings import OfflineONNXMiniLMStub
        onnx.ONNXMiniLM_L6_V2 = OfflineONNXMiniLMStub
        from athenaeum import search
        from athenaeum.storage import facade_for
        Collection.add = lambda *a, **k: os._exit(9)
        search.build_vector_index(facade_for({str(root)!r}), {str(cache)!r})
        """)
    result = subprocess.run(
        [sys.executable, "-c", killed],
        env=child_environ({
            "HOME": os.environ["HOME"],
            "ATHENAEUM_CACHE_DIR": str(cache),
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
        }),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 9, result.stderr
    assert "weeks" not in _documents(cache)  # deleted, never added
    _page(root, "sabbatical-policy", "Sabbatical leave is four weeks.")
    mtime = max(p.stat().st_mtime for p in (root / "wiki").glob("*.md"))

    assert search.vector_refresh_needed(cache, int(mtime))  # the next start
    _build(root, cache)

    assert "four weeks" in _documents(cache)


def test_a_page_the_manifest_forgot_is_replaced_not_ignored(
    root: Path, cache: Path
) -> None:
    """``add`` ignores an existing id, so one already there is deleted first."""
    _build(root, cache)
    path = cache / "vector-manifest.json"
    manifest = json.loads(path.read_text())
    del manifest["hashes"]["sabbatical-policy.md"]
    del manifest["stats"]["sabbatical-policy.md"]
    path.write_text(json.dumps(manifest))
    _page(root, "sabbatical-policy", "Sabbatical leave is six weeks.")

    _build(root, cache)

    assert "six weeks" in _documents(cache)
    assert "four weeks" not in _documents(cache)


def test_a_removed_page_leaves_the_index(root: Path, cache: Path) -> None:
    _build(root, cache)
    (root / "wiki" / "sabbatical-policy.md").unlink()

    _build(root, cache)

    assert "Sabbatical" not in _documents(cache)
    assert _indexed_hash(cache, "sabbatical-policy.md") is None


def test_an_as_of_build_clears_no_standing_failure(root: Path, cache: Path) -> None:
    hook_status.record_degradation(cache, "vector-index", "vector_refresh_failed")

    search.build_vector_index(facade_for(root), cache, as_of=date(2026, 1, 1))

    assert _events(cache) == ["vector_refresh_failed"]


def test_a_page_written_in_the_build_second_is_redone(root: Path, cache: Path) -> None:
    _build(root, cache)
    built = hook_status.vector_built_at(cache)
    assert built is not None

    assert search.vector_refresh_needed(cache, int(built))
    assert not search.vector_refresh_needed(cache, int(built) - 1)


def test_an_unwritable_build_record_is_announced_once(cache: Path) -> None:
    hook_status.record_unrecorded_build(cache, "PermissionError", 100.0)

    first = hook_status.maybe_session_notice(cache, "one") or ""
    assert "build record could not be written" in first
    assert "refresh failed" not in first
    hook_status.record_unrecorded_build(cache, "PermissionError", 200.0)
    assert hook_status.maybe_session_notice(cache, "two") is None
    detail = doctor.check_vector_health(cache).detail
    assert "build record could not be written" in detail

    hook_status.clear_vector_failures(cache)
    time.sleep(0.01)
    hook_status.record_unrecorded_build(cache, "PermissionError", 300.0)
    assert hook_status.maybe_session_notice(cache, "three")


@pytest.mark.parametrize("unrecorded", [False, True])
def test_session_start_announces_a_retry_only_for_a_failed_refresh(
    tmp_path: Path, root: Path, unrecorded: bool
) -> None:
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    home = tmp_path / "hook_home"
    cache = home / ".cache" / "athenaeum"
    (cache / "wiki-vectors").mkdir(parents=True)
    if unrecorded:
        hook_status.record_unrecorded_build(cache, "PermissionError", time.time() + 60)
    else:
        hook_status.record_degradation(cache, "vector-index", "vector_refresh_failed")

    result = subprocess.run(
        ["bash", str(SESSION_START)],
        env=child_environ({
            "HOME": str(home),
            "ATHENAEUM_CACHE_DIR": str(cache),
            "PATH": os.environ.get("PATH", ""),
            "KNOWLEDGE_ROOT": str(root),
            "ATHENAEUM_SRC": str(REPO),
            "ATHENAEUM_PYTHON": sys.executable,
            "PYTHONPATH": os.pathsep.join(
                filter(None, [str(REPO / "src"), os.environ.get("PYTHONPATH", "")])
            ),
            "ATHENAEUM_HOOK_BUDGET_SECONDS": "60",
            "ATHENAEUM_TEST_NO_AUTOFORK": "1",
        }),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert ("refresh failed -- retrying" in result.stderr) is not unrecorded
