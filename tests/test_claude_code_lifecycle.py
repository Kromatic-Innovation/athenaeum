# SPDX-License-Identifier: Apache-2.0
"""The Claude Code lifecycle hooks shipped as ``athenaeum-claude-lifecycle`` (athenaeum#3361).

One section per hook. Each behaviour of the reference shell hook the entry point
ports has a test here; the pull request maps them.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from athenaeum import claude_code_lifecycle as lc
from athenaeum.storage import LockHeld, local, repository


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


def _store(root: Path) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No deployment variable leaks in; the home directory is a temp one."""
    for name in (
        "KNOWLEDGE_ROOT",
        "KNOWLEDGE_WIKI_PATH",
        "KNOWLEDGE_RAW_PATH",
        "KNOWLEDGE_LOCK_PATH",
        "KNOWLEDGE_SESSION_ID",
        "KNOWLEDGE_REFERENCES_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CONFIG_DIR",
        "ATHENAEUM_BIN",
        "ATHENAEUM_PYTHON",
        "ANTHROPIC_API_KEY",
        "JEV_API_KEY",
        "ATHENAEUM_OP_KEY_PATH",
        "ATHENAEUM_OP_JEV_KEY_PATH",
        "ATHENAEUM_OP_TOKEN_KEYCHAIN_SERVICE",
        "OP_SERVICE_ACCOUNT_TOKEN",
        "OP_TOKEN_PREFER_ENV",
        "KNOWLEDGE_REBUILD_SETSID",
    ):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


@pytest.fixture
def kroot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(root))
    return root


@pytest.fixture
def cache(_isolate_cache_dir: Path) -> Path:
    return _isolate_cache_dir


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "core.hooksPath=", *args],
        cwd=str(root),
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        },
    )


def _repo(root: Path) -> None:
    _git(root, "init", "-q", "-b", "work")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", "seed")


def _page(wiki: Path, name: str, text: str) -> None:
    wiki.joinpath(name).write_text(text, encoding="utf-8")


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    rc = lc.main(argv)
    out, err = capsys.readouterr()
    return rc, out, err


# ---------------------------------------------------------------------------
# precompact
# ---------------------------------------------------------------------------


def test_precompact_prints_the_reference_system_message(capsys: pytest.CaptureFixture[str]) -> None:
    rc, out, err = _run(["precompact"], capsys)
    assert rc == 0 and err == ""
    assert json.loads(out) == {"systemMessage": lc.PRECOMPACT_MESSAGE}
    assert lc.PRECOMPACT_MESSAGE.startswith(
        "[Knowledge checkpoint] Context is about to be compacted."
    )
    assert "call the `remember` MCP tool now before context is lost." in lc.PRECOMPACT_MESSAGE


# ---------------------------------------------------------------------------
# memory symlinks
# ---------------------------------------------------------------------------


def test_broken_memory_symlink_is_reported_and_healthy_ones_are_not(tmp_path: Path) -> None:
    projects = tmp_path / "home" / ".claude" / "projects"
    for scope in ("broken", "healthy", "plain", ".hidden"):
        (projects / scope).mkdir(parents=True)
    (projects / "broken" / "memory").symlink_to(tmp_path / "gone")
    (tmp_path / "there").mkdir()
    (projects / "healthy" / "memory").symlink_to(tmp_path / "there")
    (projects / "plain" / "memory").mkdir()
    (projects / ".hidden" / "memory").symlink_to(tmp_path / "gone")

    broken = lc.broken_memory_links()
    assert [link.parent.name for link, _ in broken] == ["broken"]
    warning = lc.memory_link_warning()
    assert warning.startswith("[Knowledge warning] Broken memory symlinks detected:")
    assert "broken/memory -> " in warning and "gone" in warning


def test_no_projects_directory_means_no_warning() -> None:
    assert lc.memory_link_warning() == ""


# ---------------------------------------------------------------------------
# drift check
# ---------------------------------------------------------------------------


@pytest.fixture
def drift_root(kroot: Path) -> Path:
    (kroot / "raw" / "auto-memory").mkdir(parents=True)
    (kroot / "raw" / "retros").mkdir(parents=True)
    _page(kroot / "wiki", "a.md", "---\nname: A\n---\n")
    _repo(kroot)
    return kroot


def test_drift_reports_untracked_and_modified_memory(drift_root: Path) -> None:
    (drift_root / "raw" / "auto-memory" / "new.md").write_text("x", encoding="utf-8")
    (drift_root / "wiki" / "a.md").write_text("changed", encoding="utf-8")
    (drift_root / "elsewhere.md").write_text("not covered", encoding="utf-8")
    report = lc.drift_report(_store(drift_root))
    assert report.startswith("[Knowledge warning] Memory drift: 2 file(s)")
    assert "  untracked  raw/auto-memory/new.md" in report
    assert "  modified   wiki/a.md" in report
    assert "elsewhere.md" not in report
    assert "This guard is READ-ONLY" in report
    assert f"git -C {drift_root} status --short --" in report


def test_drift_is_silent_when_clean(drift_root: Path) -> None:
    assert lc.drift_report(_store(drift_root)) == ""


def test_drift_is_silent_outside_a_repository(kroot: Path) -> None:
    (kroot / "wiki" / "x.md").write_text("x", encoding="utf-8")
    assert lc.drift_report(_store(kroot)) == ""


def test_drift_is_silent_for_a_store_over_a_new_directory(tmp_path: Path, open_test_store) -> None:
    # A real store makes its directory when it opens (a detached one over a missing
    # directory used to stand for "no store"); a store with nothing in it is silent.
    assert lc.drift_report(open_test_store(tmp_path / "absent")) == ""


def test_live_lock_suppresses_the_report(drift_root: Path) -> None:
    (drift_root / "raw" / "retros" / "r.md").write_text("x", encoding="utf-8")
    (drift_root / ".athenaeum.lock").write_text(f"pid: {os.getpid()}\n", encoding="utf-8")
    assert lc.drift_report(_store(drift_root)) == ""


def test_dead_lock_does_not_suppress_and_is_named(drift_root: Path) -> None:
    (drift_root / "raw" / "retros" / "r.md").write_text("x", encoding="utf-8")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (drift_root / ".athenaeum.lock").write_text(f'"pid": {dead.pid}\n', encoding="utf-8")
    report = lc.drift_report(_store(drift_root))
    assert f"(pid {dead.pid}) is DEAD" in report


def test_unreadable_lock_holder_does_not_suppress(drift_root: Path) -> None:
    (drift_root / "raw" / "retros" / "r.md").write_text("x", encoding="utf-8")
    (drift_root / ".athenaeum.lock").write_text("nobody\n", encoding="utf-8")
    assert "holder PID could not be read" in lc.drift_report(_store(drift_root))


def test_lock_directory_with_a_pid_file_is_read(
    drift_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = drift_root.parent / "lockdir"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    monkeypatch.setenv("KNOWLEDGE_LOCK_PATH", str(lock))
    (drift_root / "raw" / "retros" / "r.md").write_text("x", encoding="utf-8")
    assert lc.drift_report(_store(drift_root)) == ""


def test_lock_holder_parses_the_tolerated_shapes(tmp_path: Path) -> None:
    for text, want in (
        ("pid: 12\n", 12),
        ("pid=34\n", 34),
        ('{"pid": 56}\n', 56),
        ("78\n", 78),
        ("", None),
    ):
        lock = tmp_path / "lock"
        lock.write_text(text, encoding="utf-8")
        assert lc._lock_holder_pid(lock) == want


def test_drift_list_is_capped(drift_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KNOWLEDGE_DRIFT_MAX_LIST", "2")
    for n in range(5):
        (drift_root / "raw" / "retros" / f"{n}.md").write_text("x", encoding="utf-8")
    report = lc.drift_report(_store(drift_root))
    assert report.count("  untracked  ") == 2
    assert "  ... and 3 more" in report


def test_drift_check_never_writes_the_index(drift_root: Path) -> None:
    index = drift_root / ".git" / "index"
    before = index.read_bytes(), index.stat().st_mtime_ns
    page = drift_root / "wiki" / "a.md"
    past = page.stat().st_mtime - 50
    os.utime(page, (past, past))  # stale stat cache: a plain `git status` would rewrite the index
    lc.drift_report(_store(drift_root))
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before


def test_a_failed_scan_is_no_report(drift_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (drift_root / "raw" / "retros" / "r.md").write_text("x", encoding="utf-8")

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("git timed out")

    monkeypatch.setattr(type(repository(drift_root)), "status", boom)
    assert lc.drift_report(_store(drift_root)) == ""


def test_drift_check_command_writes_stderr_and_exits_zero(
    drift_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (drift_root / "raw" / "retros" / "r.md").write_text("x", encoding="utf-8")
    rc, out, err = _run(["drift-check"], capsys)
    assert rc == 0 and out == ""
    assert "Memory drift: 1 file(s)" in err


def test_repository_status_codes(drift_root: Path) -> None:
    (drift_root / "raw" / "retros" / "r.md").write_text("x", encoding="utf-8")
    (drift_root / "wiki" / "a.md").write_text("changed", encoding="utf-8")
    repo = repository(drift_root)
    assert repo is not None
    found = dict(
        (path, code)
        for code, path in repo.status(
            [drift_root / "raw", drift_root / "wiki", drift_root / "absent"]
        )
    )
    assert found == {"raw/retros/r.md": "??", "wiki/a.md": " M"}


# ---------------------------------------------------------------------------
# sidecar
# ---------------------------------------------------------------------------


def test_keywords_drop_skip_words_short_segments_and_keep_the_last_five() -> None:
    assert lc.sidecar_keywords("/workspace/someone/Code/my-widget-app/src") == ["someone", "widget"]
    assert lc.sidecar_keywords("/a/bb/ccc/dddd/eeee/ffff/gggg/hhhh") == [
        "dddd",
        "eeee",
        "ffff",
        "gggg",
        "hhhh",
    ]
    assert lc.sidecar_keywords("/src/lib/app") == []


def test_sidecar_lists_matching_pages(kroot: Path) -> None:
    wiki = kroot / "wiki"
    _page(wiki, "a.md", '---\nname: "Widget Works"\ntags: [widgetworks]\n---\nbody\n')
    _page(wiki, "b.md", "---\nname: 'Other'\n---\nnothing here\n")
    _page(wiki, "_index.md", "---\nname: Index\n---\nwidgetworks\n")
    _page(wiki, "c.md", "---\ntype: x\n---\nwidgetworks but no name\n")
    _page(wiki, "d.md", "\n" * 40 + "widgetworks too deep\nname: Deep\n")
    text = lc.sidecar_context("/projects/widgetworks", _wiki_store(wiki))
    assert text.splitlines() == [
        "[Knowledge context for widgetworks]",
        "Relevant wiki pages (use `recall` MCP tool for details):",
        "  - Widget Works",
    ]


def test_sidecar_match_is_case_insensitive_and_capped_at_three(kroot: Path) -> None:
    wiki = kroot / "wiki"
    for n in range(5):
        _page(wiki, f"p{n}.md", f"---\nname: Page {n}\n---\nGADGETRON\n")
    text = lc.sidecar_context("/x/gadgetron", _wiki_store(wiki))
    assert [line for line in text.splitlines() if line.startswith("  - ")] == [
        "  - Page 0",
        "  - Page 1",
        "  - Page 2",
    ]


def test_sidecar_summary_starts_after_the_third_dash_line(kroot: Path) -> None:
    wiki = kroot / "wiki"
    _page(wiki, "a.md", "---\nname: Alpha\n---\n\nfirst para\n")
    _page(wiki, "b.md", "---\nname: Beta\n---\nintro\n---\n# Heading\n\nsummary here\n")
    text = lc.sidecar_context("/x/alpha-beta", _wiki_store(wiki))
    assert "  - Alpha" in text.splitlines()
    assert "  - Beta: summary here" in text.splitlines()


def test_sidecar_is_silent_without_a_wiki_or_keywords_or_matches(
    kroot: Path, tmp_path: Path, open_test_store
) -> None:
    assert lc.sidecar_context("/x/widget", open_test_store(tmp_path / "no-wiki")) == ""
    _page(kroot / "wiki", "a.md", "---\nname: A\n---\nwidget\n")
    assert lc.sidecar_context("/src/lib", _wiki_store(kroot / "wiki")) == ""
    assert lc.sidecar_context("/x/unrelated", _wiki_store(kroot / "wiki")) == ""


def test_sidecar_command_emits_session_start_json(
    kroot: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _page(kroot / "wiki", "a.md", "---\nname: Gizmo\n---\ngizmotron\n")
    work = tmp_path / "gizmotron"
    work.mkdir()
    monkeypatch.chdir(work)
    rc, out, err = _run(["sidecar"], capsys)
    assert rc == 0 and err == ""
    payload = json.loads(out)
    assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "  - Gizmo" in payload["hookSpecificOutput"]["additionalContext"]


def test_sidecar_command_reads_the_wiki_knowledge_wiki_path_names(
    kroot: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The hook opens its store, yet ``KNOWLEDGE_WIKI_PATH`` names its wiki (athenaeum#3919)."""
    _page(kroot / "wiki", "a.md", "---\nname: StoreWiki\n---\ngizmotron\n")
    elsewhere = tmp_path / "elsewhere" / "wiki"
    elsewhere.mkdir(parents=True)
    _page(elsewhere, "b.md", "---\nname: OverrideWiki\n---\ngizmotron\n")
    monkeypatch.setenv("KNOWLEDGE_WIKI_PATH", str(elsewhere))
    work = tmp_path / "gizmotron"
    work.mkdir()
    monkeypatch.chdir(work)
    rc, out, err = _run(["sidecar"], capsys)
    assert rc == 0 and err == ""
    context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "  - OverrideWiki" in context
    assert "StoreWiki" not in context


def test_sidecar_command_prints_nothing_when_nothing_matches(
    kroot: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _run(["sidecar"], capsys) == (0, "", "")


# ---------------------------------------------------------------------------
# index check
# ---------------------------------------------------------------------------


def test_config_env_is_written_from_athenaeum_yaml(kroot: Path, cache: Path) -> None:
    (kroot / "athenaeum.yaml").write_text(
        "auto_recall: false\nsearch_backend: fts5\nvector:\n  provider: other\n", encoding="utf-8"
    )
    lc.write_config_env(_store(kroot), cache)
    lines = (cache / "config.env").read_text(encoding="utf-8").splitlines()
    assert lines == ["AUTO_RECALL=false", "SEARCH_BACKEND=fts5", "VECTOR_PROVIDER=other"]
    assert (cache / "config.env").stat().st_mode & 0o777 == 0o600


def test_config_env_defaults_when_the_config_cannot_be_read(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.storage.loading as loading

    def boom(*_a: Any) -> Any:
        raise ValueError("bad yaml")

    # Patch the defining module, not the package's lazy name: undoing a patch of the
    # lazy name leaves a real attribute behind, which hides every later patch of
    # ``athenaeum.storage.loading.load_config`` from code that imports the package name.
    store = _store(kroot)
    monkeypatch.setattr(loading, "load_config", boom)
    assert lc._config_lines(store) == [
        "AUTO_RECALL=true",
        "SEARCH_BACKEND=fts5",
        "VECTOR_PROVIDER=chromadb",
    ]


def test_cached_credential_lines_survive_the_rewrite(kroot: Path, cache: Path) -> None:
    local.secret("config_env", cache_dir=cache).write(
        b"AUTO_RECALL=true\nJEV_API_KEY=cached\nOTHER=x\n"
    )
    held = lc.write_config_env(_store(kroot), cache)
    assert held["JEV_API_KEY"] == "cached"
    assert "OTHER" not in held


def test_missing_credentials_are_fetched_from_1password(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local.secret("config_env", cache_dir=cache).write(b"ANTHROPIC_API_KEY=old\nJEV_API_KEY=keep\n")
    monkeypatch.setenv("ATHENAEUM_OP_KEY_PATH", "op://vault/item/credential")
    monkeypatch.setattr(local, "which", lambda name, **_k: f"/bin/{name}")
    asked: list[str] = []
    monkeypatch.setattr(lc, "op_read", lambda ref: asked.append(ref) or "fresh")
    held = lc.write_config_env(_store(kroot), cache)
    assert asked == ["op://vault/item/credential"]  # no reference configured for JEV_API_KEY
    assert held["ANTHROPIC_API_KEY"] == "fresh" and held["JEV_API_KEY"] == "keep"


def test_a_credential_already_in_the_environment_is_not_fetched(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    monkeypatch.setenv("JEV_API_KEY", "from-env")
    monkeypatch.setenv("ATHENAEUM_OP_KEY_PATH", "op://vault/item/credential")
    monkeypatch.setattr(local, "which", lambda name, **_k: f"/bin/{name}")
    monkeypatch.setattr(lc, "op_read", lambda ref: pytest.fail("fetched"))
    lc.write_config_env(_store(kroot), cache)


def _done(rc: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, out, err)


def _keychain_runner(calls: list[Any], result: Any) -> Any:
    def runner(argv: Any, **kw: Any) -> Any:
        calls.append((list(argv), kw))
        if isinstance(result, BaseException):
            raise result
        return result

    return runner


def test_keychain_token_unset_service_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lc.sys, "platform", "darwin")
    lc._op_token_from_keychain(runner=lambda *a, **k: pytest.fail("ran"))
    token_set = "OP_SERVICE_ACCOUNT_TOKEN" in os.environ
    assert not token_set


def test_keychain_token_read_wins_via_security_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lc.sys, "platform", "darwin")
    monkeypatch.setenv("ATHENAEUM_OP_TOKEN_KEYCHAIN_SERVICE", "svc")
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "inherited")
    calls: list[Any] = []
    lc._op_token_from_keychain(runner=_keychain_runner(calls, _done(0, "fresh\n")))
    is_fresh = os.environ["OP_SERVICE_ACCOUNT_TOKEN"] == "fresh"
    assert is_fresh
    argv, kw = calls[0]
    assert argv == [
        "/usr/bin/security", "find-generic-password",
        "-s", "svc", "-a", "service-account-token", "-w",
    ]  # fmt: skip
    assert kw["timeout"] > 0


def test_keychain_token_custom_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lc.sys, "platform", "darwin")
    monkeypatch.setenv("ATHENAEUM_OP_TOKEN_KEYCHAIN_SERVICE", "svc")
    monkeypatch.setenv("ATHENAEUM_OP_TOKEN_KEYCHAIN_ACCOUNT", "acct")
    calls: list[Any] = []
    lc._op_token_from_keychain(runner=_keychain_runner(calls, _done(0, "t")))
    assert calls[0][0][5] == "acct"


def test_keychain_token_prefer_env_keeps_inherited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lc.sys, "platform", "darwin")
    monkeypatch.setenv("ATHENAEUM_OP_TOKEN_KEYCHAIN_SERVICE", "svc")
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "inherited")
    monkeypatch.setenv("OP_TOKEN_PREFER_ENV", "1")
    lc._op_token_from_keychain(runner=lambda *a, **k: pytest.fail("ran"))
    is_inherited = os.environ["OP_SERVICE_ACCOUNT_TOKEN"] == "inherited"
    assert is_inherited


@pytest.mark.parametrize(
    "result",
    [
        _done(0, ""),
        _done(0, "  \n"),
        _done(44, "tok", "not found"),
        subprocess.TimeoutExpired(["security"], 5),
        FileNotFoundError("security"),
        PermissionError("nope"),
    ],
)
def test_keychain_token_failures_never_overwrite_or_raise(
    monkeypatch: pytest.MonkeyPatch, result: Any
) -> None:
    monkeypatch.setattr(lc.sys, "platform", "darwin")
    monkeypatch.setenv("ATHENAEUM_OP_TOKEN_KEYCHAIN_SERVICE", "svc")
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "inherited")
    lc._op_token_from_keychain(runner=_keychain_runner([], result))
    is_inherited = os.environ["OP_SERVICE_ACCOUNT_TOKEN"] == "inherited"
    assert is_inherited


def test_keychain_token_non_macos_is_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lc.sys, "platform", "linux")
    monkeypatch.setenv("ATHENAEUM_OP_TOKEN_KEYCHAIN_SERVICE", "svc")
    lc._op_token_from_keychain(runner=lambda *a, **k: pytest.fail("ran"))
    token_set = "OP_SERVICE_ACCOUNT_TOKEN" in os.environ
    assert not token_set


def test_op_read_refuses_without_a_service_account_token() -> None:
    assert lc.op_read("op://v/i/f", runner=lambda *a, **k: pytest.fail("ran")) is None


def test_op_read_returns_the_value_and_runs_non_interactively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "t")
    seen: dict[str, Any] = {}

    def runner(argv: list[str], **kw: Any) -> Any:
        seen.update(argv=argv, **kw)
        return _done(0, "secret\n")

    assert lc.op_read("op://v/i/f", runner=runner) == "secret"
    assert seen["argv"] == ["op", "read", "op://v/i/f"]
    assert seen["timeout"] == 15
    assert seen["env"]["OP_BIOMETRIC_UNLOCK_ENABLED"] == "false"


def test_op_read_retries_a_rate_limit_then_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "t")
    calls: list[int] = []
    sleeps: list[float] = []

    def runner(argv: list[str], **kw: Any) -> Any:
        calls.append(1)
        return _done(1, err="[ERROR] error initializing client: Too many requests")

    assert lc.op_read("op://v/i/f", runner=runner, sleep=sleeps.append) is None
    assert len(calls) == 4 and sleeps == [2, 4, 8]


def test_op_read_does_not_retry_other_failures_or_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "t")
    calls: list[int] = []

    def failing(argv: list[str], **kw: Any) -> Any:
        calls.append(1)
        return _done(1, err="not found")

    def hanging(argv: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    assert lc.op_read("op://v/i/f", runner=failing) is None and len(calls) == 1
    assert lc.op_read("op://v/i/f", runner=hanging) is None


def test_stopwords_cache_is_the_search_stopword_list(cache: Path) -> None:
    from athenaeum.search import STOPWORDS

    lc.write_stopwords_cache(cache)
    assert (cache / "stopwords.txt").read_text(encoding="utf-8").split() == list(STOPWORDS)


def _fts5_index(cache: Path, pages: int) -> Path:
    import sqlite3

    db = cache / "wiki-index.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE pages (x)")
    conn.executemany("INSERT INTO pages VALUES (?)", [(n,) for n in range(pages)])
    conn.commit()
    conn.close()
    return db


def test_missing_index_starts_a_background_build(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[tuple[str, ...]] = []
    monkeypatch.setattr(lc, "spawn_rebuild", lambda *a: started.append(a))
    notes = lc.index_freshness(_store(kroot), cache, "fts5")
    assert started == [()]
    assert notes == [
        "[Knowledge] No fts5 index found — building in background. Recall unavailable this session."
    ]


def test_present_index_reports_its_count_and_never_rebuilds(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc, "spawn_rebuild", lambda *a: pytest.fail("rebuilt"))
    _page(kroot / "wiki", "a.md", "x")
    old = os.path.getmtime(kroot / "wiki" / "a.md") - 100
    os.utime(kroot / "wiki" / "a.md", (old, old))
    _fts5_index(cache, 3)
    notes = lc.index_freshness(_store(kroot), cache, "fts5")
    assert notes == ["[Knowledge] FTS5 index: 3 wiki pages"]


def test_stale_index_and_newer_wiki_are_reported(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _fts5_index(cache, 1)
    _page(kroot / "wiki", "a.md", "x")
    old = os.path.getmtime(db) - 3 * 86400
    os.utime(db, (old, old))
    notes = lc.index_freshness(_store(kroot), cache, "fts5")
    assert notes[1].startswith("[Knowledge] Index is 72h old — run `athenaeum reindex`")
    monkeypatch.setenv("KNOWLEDGE_STALE_SECONDS", str(10 * 86400))
    notes = lc.index_freshness(_store(kroot), cache, "fts5")
    assert notes[1].startswith("[Knowledge] Wiki has been updated since last rebuild")


def test_unreadable_count_is_reported_as_unavailable(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (cache / "wiki-index.db").write_bytes(b"not sqlite")
    assert (
        lc.index_freshness(_store(kroot), cache, "fts5")[0]
        == "[Knowledge] FTS5 index present (count unavailable)"
    )
    (cache / "wiki-vectors").mkdir()
    monkeypatch.setattr("athenaeum.search.vector_index_count", lambda _c: 7)
    notes = lc.index_freshness(_store(kroot), cache, "vector")
    assert notes[0] == "[Knowledge] Vector index: 7 wiki pages"


def test_index_check_command(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(lc, "spawn_rebuild", lambda *a: None)
    rc, out, err = _run(["index-check"], capsys)
    assert rc == 0 and out == ""
    assert "No " in err and "building in background" in err
    assert (cache / "config.env").exists() and (cache / "stopwords.txt").exists()


def _decision_log(cache: Path) -> Path:
    from athenaeum.access.audit import append_decision

    for _ in range(3):
        append_decision(right="read", outcome="granted", reason="granted", cache_dir=cache)
    return cache / "access-decisions" / "main.jsonl"


def _start(
    source: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> str:
    monkeypatch.setattr(lc, "spawn_rebuild", lambda *a: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"source": source})))
    rc, out, _err = _run(["index-check"], capsys)
    assert rc == 0
    return out


def _unsealed(log: Path) -> None:
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    head = {"hash": rows[-2]["prev"], "seq": rows[-3]["seq"]}
    log.with_name("main.head.json").write_text(json.dumps(head), encoding="utf-8")


def _torn(log: Path) -> None:
    from athenaeum.access.audit import AuditUnwritable, append_decision

    with log.open("a", encoding="utf-8") as out:
        out.write('{"seq": 999999, "prev": "ab')
    # Not the start of any row the log writes, so the log stops there, whether the
    # next append is refused or written onto the line.
    with contextlib.suppress(AuditUnwritable):
        append_decision(
            right="read", outcome="granted", reason="granted", cache_dir=log.parent.parent
        )


def _cut_off(log: Path) -> None:
    """A write cut off part way: half a row and no newline, nothing appended since."""
    last = log.read_text(encoding="utf-8").splitlines()[-1]
    with log.open("a", encoding="utf-8") as out:
        out.write(last[: len(last) // 2])


def _unwritable(log: Path) -> None:
    log.chmod(0o400)


@pytest.mark.parametrize(
    ("damage", "command"),
    [(_unsealed, "verify"), (_torn, "reseal"), (_unwritable, "verify")],
)
def test_session_start_says_the_decision_log_needs_attention(
    damage: Callable[[Path], None],
    command: str,
    kroot: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    log = _decision_log(cache)
    damage(log)
    try:
        notice = json.loads(_start("startup", monkeypatch, capsys))["systemMessage"]
        assert "the access decision log" in notice
        assert f"athenaeum access log {command}" in notice
        assert _start("resume", monkeypatch, capsys) == ""
        assert _start("compact", monkeypatch, capsys) == ""
        assert _start("clear", monkeypatch, capsys) == ""
    finally:
        log.chmod(0o600)


def test_a_held_decision_log_lock_does_not_hold_the_session_up(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _decision_log(cache)
    held = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, sys, time\n"
            "f = open(sys.argv[1], 'a')\n"
            "fcntl.flock(f, fcntl.LOCK_EX)\n"
            "print('held', flush=True)\n"
            "time.sleep(30)\n",
            str(cache / "access-decisions.lock"),
        ],
        stdout=subprocess.PIPE,
    )
    try:
        assert held.stdout is not None and held.stdout.readline().strip() == b"held"
        began = time.monotonic()
        assert _start("startup", monkeypatch, capsys) == ""
        assert time.monotonic() - began < 5
    finally:
        held.kill()
        held.wait()


def test_a_payload_that_never_ends_does_not_hold_the_session_up(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _unsealed(_decision_log(cache))
    monkeypatch.setattr(lc, "spawn_rebuild", lambda *a: None)
    read_end, write_end = os.pipe()  # the writer never closes
    stdin = os.fdopen(read_end, encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", stdin)
    # Should the hook not bound its read, the writer closes and the test fails on time.
    closer = threading.Timer(8, os.close, (write_end,))
    closer.start()
    try:
        began = time.monotonic()
        rc, out, _err = _run(["index-check"], capsys)

        assert rc == 0
        assert time.monotonic() - began < 5
        assert "the access decision log" in json.loads(out)["systemMessage"]
    finally:
        if closer.is_alive():
            closer.cancel()
            os.close(write_end)
        closer.join()
        stdin.close()


def test_session_start_says_nothing_of_a_sound_decision_log(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _decision_log(cache)
    assert _start("startup", monkeypatch, capsys) == ""


def test_index_check_without_a_wiki_writes_nothing(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(tmp_path / "absent"))
    assert _run(["index-check"], capsys) == (0, "", "")
    assert not (cache / "config.env").exists()


def test_a_failing_hook_still_exits_zero(
    kroot: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("cache unwritable")

    monkeypatch.setattr(lc, "write_config_env", boom)
    assert _run(["index-check"], capsys)[0] == 0


# ---------------------------------------------------------------------------
# session-end
# ---------------------------------------------------------------------------


def test_session_end_spawns_a_detached_rebuild_for_the_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spawned: list[tuple[list[str], bool]] = []
    monkeypatch.setattr(
        local, "spawn", lambda argv, detach=True, **_k: spawned.append((argv, detach))
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s-1"})))
    assert _run(["session-end"], capsys) == (0, "", "")
    argv, detach = spawned[0]
    assert detach is True
    assert argv[1:] == [
        "-m",
        "athenaeum.claude_code_lifecycle",
        "rebuild",
        "--references-session",
        "s-1",
    ]


def test_session_end_without_a_payload_still_spawns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spawned: list[list[str]] = []
    monkeypatch.setattr(local, "spawn", lambda argv, **_k: spawned.append(argv))
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert _run(["session-end"], capsys)[0] == 0
    assert spawned[0][-1] == "rebuild"


# ---------------------------------------------------------------------------
# rebuild worker
# ---------------------------------------------------------------------------


class FakeAthenaeum:
    """Records each ``athenaeum`` call and answers from a script."""

    def __init__(self, answers: dict[str, Any] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.answers = answers or {}

    def __call__(self, argv: list[str], **kw: Any) -> Any:
        args = argv[1:]
        self.calls.append(args)
        key = "references" if "--references-only" in args else args[0]
        answer = self.answers.get(
            key, _done(0, '{"reindexed": true}' if key == "session-end" else "")
        )
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _rebuild(kroot: Path, cache: Path, fake: FakeAthenaeum, **kw: Any) -> lc.Rebuild:
    opts: dict[str, Any] = {"force": False, "session": "", "references_session": ""} | kw
    return lc.Rebuild(store=_store(kroot), cache_dir=cache, runner=fake, **opts)


def _log(cache: Path) -> str:
    return (cache / "rebuild.log").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _fake_bin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATHENAEUM_BIN", "athenaeum")


def test_rebuild_does_nothing_without_a_wiki(tmp_path: Path, cache: Path) -> None:
    fake = FakeAthenaeum()
    assert _rebuild(tmp_path / "absent", cache, fake).execute() == 0
    assert fake.calls == []


def test_clean_rebuild_runs_session_end_and_advances_the_stamp(kroot: Path, cache: Path) -> None:
    fake = FakeAthenaeum()
    assert _rebuild(kroot, cache, fake, session="s", references_session="r").execute() == 0
    common = ["--path", str(kroot), "--cache-dir", str(cache)]
    assert fake.calls == [
        ["session-end", "--references-only", "r", *common],
        ["session-end", *common, "--session", "s"],
    ]
    assert (cache / "rebuild.stamp").exists()
    log = _log(cache)
    assert "no existing fts5 index — building" in log and "stamp advanced" in log
    assert not (cache / "rebuild.lock" / "pid").exists()


def test_reference_determination_outcomes_are_logged_and_never_fatal(
    kroot: Path, cache: Path
) -> None:
    _rebuild(kroot, cache, FakeAthenaeum()).execute()
    assert "reference determination skipped — no session id" in _log(cache)
    fake = FakeAthenaeum(
        {"references": _done(2, err="error: unrecognized arguments: --references-only")}
    )
    _rebuild(kroot, cache, fake, references_session="r1", force=True).execute()
    assert "reference determination UNSUPPORTED for session r1" in _log(cache)
    fake = FakeAthenaeum({"references": _done(1, err="boom")})
    assert _rebuild(kroot, cache, fake, references_session="r2", force=True).execute() == 0
    assert "reference determination FAILED for session r2 (rc=1)" in _log(cache)


def test_references_session_defaults_to_the_ingest_session(kroot: Path, cache: Path) -> None:
    fake = FakeAthenaeum()
    _rebuild(kroot, cache, fake, session="s9").execute()
    assert fake.calls[0][:3] == ["session-end", "--references-only", "s9"]


def test_change_gate_skips_an_unchanged_corpus_and_force_bypasses_it(
    kroot: Path, cache: Path
) -> None:
    _page(kroot / "wiki", "a.md", "x")
    _fts5_index(cache, 1)
    old = os.path.getmtime(kroot / "wiki" / "a.md") - 100
    os.utime(kroot / "wiki" / "a.md", (old, old))
    (cache / "rebuild.stamp").write_text("", encoding="utf-8")
    fake = FakeAthenaeum()
    assert _rebuild(kroot, cache, fake, references_session="r").execute() == 0
    assert [c[0] for c in fake.calls] == ["session-end"]  # determination only
    assert "no corpus change since last build" in _log(cache)
    fake = FakeAthenaeum()
    _rebuild(kroot, cache, fake, force=True).execute()
    assert fake.calls[-1][-1] == "--full"
    assert "force flag set — bypassing change-gate" in _log(cache)


def test_raw_changes_open_the_change_gate(kroot: Path, cache: Path) -> None:
    _fts5_index(cache, 1)
    (cache / "rebuild.stamp").write_text("", encoding="utf-8")
    old = os.path.getmtime(cache / "rebuild.stamp") - 100
    os.utime(cache / "rebuild.stamp", (old, old))
    (kroot / "raw").mkdir()
    (kroot / "raw" / "new.md").write_text("x", encoding="utf-8")
    _rebuild(kroot, cache, FakeAthenaeum()).execute()
    assert "corpus changed" in _log(cache)


def test_a_live_lock_holder_skips_the_run(kroot: Path, cache: Path) -> None:
    lock = cache / "rebuild.lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    fake = FakeAthenaeum()
    assert _rebuild(kroot, cache, fake).execute() == 0
    assert [c for c in fake.calls if "--references-only" not in c] == []
    assert f"another rebuild in progress (pid={os.getpid()} alive), skipping" in _log(cache)
    assert (lock / "pid").read_text(encoding="utf-8") == f"{os.getpid()}\n"


def test_a_dead_holder_is_reclaimed(kroot: Path, cache: Path) -> None:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    lock = cache / "rebuild.lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{dead.pid}\n", encoding="utf-8")
    (lock / "pgid").write_text(f"{dead.pid}\n", encoding="utf-8")
    fake = FakeAthenaeum()
    assert _rebuild(kroot, cache, fake).execute() == 0
    assert f"reclaiming lock (recorded pid={dead.pid} dead/absent)" in _log(cache)
    assert any(c[0] == "session-end" and "--references-only" not in c for c in fake.calls)


def test_reclaim_keeps_a_claim_another_contender_made_first(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    lock_dir = cache / "rebuild.lock"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text(f"{dead.pid}\n", encoding="utf-8")
    logs: list[str] = []
    lock = lc.RebuildLock(cache, logs.append)

    def rival_reclaims(_pid: Any, _pgid: Any) -> None:
        (lock_dir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

    monkeypatch.setattr(lock, "_reap", rival_reclaims)
    assert lock.acquire() is False
    assert (lock_dir / "pid").read_text(encoding="utf-8") == f"{os.getpid()}\n"
    assert logs[-1] == "lost reclaim race — another rebuild took the lock, skipping"


def test_a_live_orphan_group_of_a_dead_leader_is_reaped(cache: Path) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    try:
        lock = lc.RebuildLock(cache, lambda _m: None)
        lock._reap(None, child.pid)  # group leader recorded, holder pid unknown: no group kill
        assert child.poll() is None
        logs: list[str] = []
        lock = lc.RebuildLock(cache, logs.append)
        lock._reap(child.pid, child.pid)
        assert child.wait(timeout=10) != 0
        assert logs[0] == f"reaping still-present recorded pid={child.pid}"
    finally:
        if child.poll() is None:
            child.kill()


def test_graceful_partial_reindexes_and_still_advances_the_stamp(kroot: Path, cache: Path) -> None:
    fake = FakeAthenaeum({"session-end": _done(75)})
    assert _rebuild(kroot, cache, fake).execute() == 0
    assert fake.calls[-1][0] == "reindex"
    log = _log(cache)
    assert "resumable-partial (rc=75)" in log and "stamp advanced" in log


def test_a_refused_run_lock_is_not_logged_as_partial_progress_and_holds_the_stamp(
    kroot: Path, cache: Path, tmp_path: Path
) -> None:
    said = str(LockHeld(tmp_path / ".athenaeum.lock", {"pid": "4242"}))
    fake = FakeAthenaeum({"session-end": _done(75, err=f"error: {said}\n")})
    assert _rebuild(kroot, cache, fake).execute() == 0
    log = _log(cache)
    assert "partial" not in log and "PID 4242" in log
    assert "session-end did not run (rc=75)" in log
    assert not (cache / "rebuild.stamp").exists()  # nothing was ingested: try again


def test_failed_ingest_degrades_to_reindex_and_holds_the_stamp(kroot: Path, cache: Path) -> None:
    fake = FakeAthenaeum({"session-end": _done(1, err="lock held")})
    assert _rebuild(kroot, cache, fake).execute() == 0
    assert fake.calls[-1][0] == "reindex"
    assert not (cache / "rebuild.stamp").exists()
    log = _log(cache)
    assert "session-end failed (rc=1) — degrading to reindex-only" in log
    assert "ingest degraded this run — stamp NOT advanced" in log


def test_a_timed_out_ingest_is_a_hard_kill(kroot: Path, cache: Path) -> None:
    fake = FakeAthenaeum({"session-end": subprocess.TimeoutExpired(["athenaeum"], 900)})
    assert _rebuild(kroot, cache, fake).execute() == 0
    log = _log(cache)
    assert "TIMEOUT after 900s (rc=124) — HARD KILL" in log
    assert "session-end failed (rc=124)" in log
    assert not (cache / "rebuild.stamp").exists()


def test_a_failed_reindex_fallback_aborts_without_a_stamp(kroot: Path, cache: Path) -> None:
    fake = FakeAthenaeum({"session-end": _done(1), "reindex": _done(1)})
    assert _rebuild(kroot, cache, fake).execute() == 1
    assert not (cache / "rebuild.stamp").exists()
    assert not (cache / "rebuild.lock" / "pid").exists()


def test_the_vector_backend_needs_no_second_command_for_fts5(kroot: Path, cache: Path) -> None:
    """``session-end`` refreshes both indexes itself (athenaeum#4418)."""
    local.secret("config_env", cache_dir=cache).write(b"SEARCH_BACKEND=vector\n")
    fake = FakeAthenaeum({"session-end": _done(0, '{"reindexed": false}')})
    assert _rebuild(kroot, cache, fake).execute() == 0
    assert [c[0] for c in fake.calls] == ["session-end"]
    assert (cache / "rebuild.stamp").exists()


def test_an_fts5_index_that_was_not_refreshed_opens_the_change_gate(
    kroot: Path, cache: Path
) -> None:
    """``session-end`` only logs that failure, so the stamp moves on without it."""
    local.secret("config_env", cache_dir=cache).write(b"SEARCH_BACKEND=vector\n")
    (cache / "wiki-vectors").mkdir()
    _fts5_index(cache, 1)
    manifest = cache / "fts5-manifest.json"
    manifest.write_text('{"version": 1, "hashes": {}}', encoding="utf-8")
    (cache / "rebuild.stamp").write_text("", encoding="utf-8")
    fake = FakeAthenaeum()
    assert _rebuild(kroot, cache, fake).execute() == 0
    assert fake.calls == [] and "no corpus change" in _log(cache)

    manifest.unlink()  # what a failed refresh leaves
    assert _rebuild(kroot, cache, fake).execute() == 0
    assert [c[0] for c in fake.calls] == ["session-end"]
    assert "did not finish — rebuilding" in _log(cache)


def test_fts5_is_refreshed_while_compile_is_switched_off(kroot: Path, cache: Path) -> None:
    local.secret("config_env", cache_dir=cache).write(b"SEARCH_BACKEND=vector\n")
    off = _done(0, '{"command": "session-end", "noop": true, "reason": "disabled"}')
    fake = FakeAthenaeum({"session-end": off})
    assert _rebuild(kroot, cache, fake).execute() == 0
    assert fake.calls[-1][:3] == ["reindex", "--backend", "fts5"]
    (cache / "rebuild.stamp").unlink()
    fake = FakeAthenaeum({"session-end": off, "reindex": _done(1)})
    assert _rebuild(kroot, cache, fake).execute() == 1
    assert not (cache / "rebuild.stamp").exists()


def test_api_key_in_config_env_is_exported_for_the_ingest(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local.secret("config_env", cache_dir=cache).write(b"ANTHROPIC_API_KEY=k\n")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _rebuild(kroot, cache, FakeAthenaeum()).execute()
    from_file = os.environ.get("ANTHROPIC_API_KEY") == "k"
    assert from_file
    assert "key=yes" in _log(cache)


def test_oversized_log_is_rotated_before_the_run_writes(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_REBUILD_LOG_MAX_BYTES", "10")
    (cache / "rebuild.log").write_text("old line that is long\n", encoding="utf-8")
    _rebuild(kroot, cache, FakeAthenaeum()).execute()
    assert (cache / "rebuild.log.1").read_text(encoding="utf-8") == "old line that is long\n"
    assert "rotated rebuild.log (was 22 bytes, max 10)" in _log(cache)


def test_athenaeum_entrypoint_resolution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_test_store
) -> None:
    run = lc.Rebuild(
        force=False,
        session="",
        references_session="",
        store=open_test_store(tmp_path / "knowledge"),
        cache_dir=tmp_path,
    )
    assert run.athenaeum_argv() == ["athenaeum"]
    monkeypatch.delenv("ATHENAEUM_BIN")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    monkeypatch.setenv("ATHENAEUM_PYTHON", str(bindir / "python"))
    assert run.athenaeum_argv()[1] == "-c"
    (bindir / "athenaeum").write_text("#!/bin/sh\n", encoding="utf-8")
    assert run.athenaeum_argv() == [str(bindir / "athenaeum")]


def test_rebuild_command_reads_session_flags_and_env(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake_execute(self: lc.Rebuild) -> int:
        seen.update(session=self.session, refs=self.references_session, force=self.force)
        return 0

    monkeypatch.setattr(lc.Rebuild, "execute", fake_execute)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "env-sid")
    assert lc.main(["rebuild", "--force"]) == 0
    assert seen == {"session": "env-sid", "refs": "env-sid", "force": True}
    monkeypatch.setenv("KNOWLEDGE_REFERENCES_SESSION_ID", "ref-env")
    lc.main(["rebuild", "--session", "flag-sid"])
    assert seen == {"session": "flag-sid", "refs": "ref-env", "force": False}


def test_unknown_subcommand_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert lc.main(["nope"]) == 2


def test_console_script_is_registered() -> None:
    import importlib.metadata

    scripts = {ep.name: ep.value for ep in importlib.metadata.entry_points(group="console_scripts")}
    assert scripts["athenaeum-claude-lifecycle"] == "athenaeum.claude_code_lifecycle:main"


# ---------------------------------------------------------------------------
# invalid storage config (athenaeum#3919, operator ruling 2026-12-23)
# ---------------------------------------------------------------------------


@pytest.fixture
def bad_root(kroot: Path) -> Path:
    """A knowledge root whose storage config cannot be opened."""
    kroot.joinpath("athenaeum.yaml").write_text("storage:\n  backend: bogus\n", encoding="utf-8")
    return kroot


def _system_message(out: str) -> str:
    """The one ``systemMessage`` line a hook printed on stdout."""
    message = json.loads(out)["systemMessage"]
    assert "\n" not in message
    assert "bogus" in message
    return message


def test_sidecar_with_an_invalid_config_skips_and_says_so_on_stdout(
    bad_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _page(bad_root / "wiki", "proj.md", "---\nname: x\n---\nbody\n")
    rc, out, err = _run(["sidecar"], capsys)
    assert rc == 0
    assert _system_message(out).startswith(
        "athenaeum: storage config invalid, wiki context skipped: "
    )
    assert "hookSpecificOutput" not in json.loads(out)


def test_index_check_with_an_invalid_config_skips_and_says_so_on_stdout(
    bad_root: Path, cache: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc, "spawn_rebuild", lambda *a: pytest.fail("rebuilt"))
    rc, out, err = _run(["index-check"], capsys)
    assert rc == 0
    assert _system_message(out).startswith(
        "athenaeum: storage config invalid, index check skipped: "
    )
    assert not (cache / "config.env").exists()


def test_session_end_with_an_invalid_config_does_not_spawn_and_says_so(
    bad_root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc, "spawn_rebuild", lambda *a: pytest.fail("rebuilt"))
    monkeypatch.setattr("sys.stdin", io.StringIO('{"session_id": "s1"}'))
    rc, out, err = _run(["session-end"], capsys)
    assert rc == 0
    assert _system_message(out).startswith(
        "athenaeum: storage config invalid, session-end processing skipped: "
    )


def test_rebuild_with_an_invalid_config_is_refused_in_the_log(
    bad_root: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, _out, _err = _run(["rebuild"], capsys)
    assert rc == 1
    assert "rebuild: REFUSED: storage.backend must be one of" in _log(cache)


def test_rebuild_with_a_store_that_cannot_be_opened_is_refused_in_the_log(
    kroot: Path, cache: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open failure other than an invalid config is refused the same way."""

    def cannot_open() -> Any:
        raise RuntimeError("no repository here")

    monkeypatch.setattr(lc, "_open_store", cannot_open)
    rc, _out, err = _run(["rebuild"], capsys)
    assert rc == 1
    assert "error: knowledge store could not be opened: no repository here" in err
    assert "rebuild: REFUSED: knowledge store could not be opened: no repository here" in _log(
        cache
    )


def test_session_start_says_a_write_to_the_decision_log_was_cut_off(
    kroot: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cut_off(_decision_log(cache))

    notice = json.loads(_start("startup", monkeypatch, capsys))["systemMessage"]

    assert "holds a torn line" in notice
    assert "athenaeum access log reseal" in notice
