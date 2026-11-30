# SPDX-License-Identifier: Apache-2.0
"""The one hardened git runner (athenaeum#3507).

Every git call in the storage seam has a timeout, no terminal, no standard
input, no prompts, a pinned locale, and runs with hooks and commit signing off
unless ``storage.git.hooks_and_signing`` turns them back on.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from athenaeum.config import StorageConfigError, resolve_storage_git_hooks_and_signing
from athenaeum.storage.backend import Key
from athenaeum.storage.backends import git as git_module
from athenaeum.storage.backends import gitexec
from athenaeum.storage.backends.git import GitBackend, HistoryUnavailable
from tests.storage.test_git_backend import clean_git_env, git, init_repo  # noqa: F401

NOTE = Key("pages", "people/ada.md")


@pytest.fixture(autouse=True)
def _runner_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(gitexec.ENV_HOOKS_AND_SIGNING, raising=False)
    gitexec.set_hooks_and_signing(False)
    yield
    gitexec.set_hooks_and_signing(False)


def _fake_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """Put a ``git`` first on PATH that runs the Python *body* instead of git."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    script = bindir / "git"
    script.write_text(f"#!{sys.executable}\nimport os, sys, time, json\n{body}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return script


# -- the timeout ------------------------------------------------------------------------


def test_a_hanging_git_hits_the_timeout_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_git(tmp_path, monkeypatch, "time.sleep(6)")
    started = time.monotonic()
    with pytest.raises(gitexec.GitTimeoutError) as raised:
        gitexec.run_git(tmp_path, "status", timeout=0.5)
    assert time.monotonic() - started < 4
    assert raised.value.command == "git status"
    assert isinstance(raised.value, subprocess.CalledProcessError)
    assert "timed out" in str(raised.value)


def test_a_storage_operation_on_a_hanging_git_raises_instead_of_hanging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "kb")
    _fake_git(tmp_path, monkeypatch, "time.sleep(6)")
    monkeypatch.setattr(gitexec, "DEFAULT_TIMEOUT", 0.5)
    started = time.monotonic()
    with pytest.raises(gitexec.GitTimeoutError):
        git_module.repo_head(repo)
    assert time.monotonic() - started < 4


def test_the_timeout_kills_what_git_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pidfile = tmp_path / "child.pid"
    _fake_git(
        tmp_path,
        monkeypatch,
        "import subprocess\n"
        "child = subprocess.Popen(['sleep', '30'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(30)",
    )
    started = time.monotonic()
    with pytest.raises(gitexec.GitTimeoutError):
        gitexec.run_git(tmp_path, "fetch", timeout=1)
    assert time.monotonic() - started < 6, "a grandchild held the pipes open"
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("the process git started survived the timeout")


def test_a_descendant_in_its_own_session_cannot_hang_the_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pidfile = tmp_path / "daemon.pid"
    _fake_git(
        tmp_path,
        monkeypatch,
        "import subprocess\n"
        "daemon = subprocess.Popen(['sleep', '20'], start_new_session=True)\n"
        f"open({str(pidfile)!r}, 'w').write(str(daemon.pid))\n"
        "time.sleep(30)",
    )
    monkeypatch.setattr(gitexec, "_REAP_TIMEOUT", 0.5)
    started = time.monotonic()
    try:
        with pytest.raises(gitexec.GitTimeoutError):
            gitexec.run_git(tmp_path, "fetch", timeout=0.5)
        assert time.monotonic() - started < 6, "the daemon's open pipes hung the caller"
    finally:
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), 9)
            except ProcessLookupError:
                pass


# -- no terminal, no stdin, no prompts, one locale --------------------------------------


def test_a_prompting_git_gets_no_tty_stdin_or_askpass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = tmp_path / "seen.json"
    _fake_git(
        tmp_path,
        monkeypatch,
        "try:\n"
        "    open('/dev/tty').close()\n"
        "    tty = True\n"
        "except OSError:\n"
        "    tty = False\n"
        "report = {\n"
        "    'tty': tty,\n"
        "    'stdin_isatty': os.isatty(0),\n"
        "    'stdin_is_devnull': os.fstat(0).st_rdev == os.stat(os.devnull).st_rdev,\n"
        "    'stdin_read': os.read(0, 10).decode(),\n"
        "    'prompt': os.environ.get('GIT_TERMINAL_PROMPT'),\n"
        "    'askpass': os.environ.get('GIT_ASKPASS'),\n"
        "    'ssh_askpass': os.environ.get('SSH_ASKPASS'),\n"
        "    'lc_all': os.environ.get('LC_ALL'),\n"
        "    'argv': sys.argv[1:],\n"
        "}\n"
        f"open({str(seen)!r}, 'w').write(json.dumps(report))\n",
    )
    monkeypatch.setenv("GIT_ASKPASS", "/usr/bin/some-askpass")
    monkeypatch.setenv("SSH_ASKPASS", "/usr/bin/some-ssh-askpass")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    gitexec.run_git(tmp_path, "fetch", "origin")
    report = json.loads(seen.read_text())
    assert report["tty"] is False
    assert report["stdin_isatty"] is False
    assert report["stdin_is_devnull"] is True
    assert report["stdin_read"] == ""
    assert report["prompt"] == "0"
    assert report["askpass"] == ""
    assert report["ssh_askpass"] == ""
    assert report["lc_all"] == "C"
    assert "core.askPass=" in report["argv"]


def test_input_is_still_passed_when_the_caller_gives_some(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "kb")
    result = gitexec.run_git(repo, "hash-object", "--stdin", input=b"hello\n", text=True)
    assert result.stdout.strip() == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_a_failure_carries_the_full_command(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "kb")
    with pytest.raises(gitexec.GitCommandError) as raised:
        gitexec.run_git(repo, "rev-parse", "--verify", "refs/heads/nope^{commit}", text=True)
    exc = raised.value
    assert isinstance(exc, subprocess.CalledProcessError)
    assert exc.command == "git rev-parse --verify refs/heads/nope^{commit}"
    assert exc.cmd == ["git", "rev-parse", "--verify", "refs/heads/nope^{commit}"]
    assert exc.returncode != 0
    assert exc.argv[0] == "git" and "core.hooksPath=" + gitexec._no_hooks_dir() in exc.argv


def test_check_false_returns_the_exit_code(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "kb")
    result = gitexec.run_git(repo, "rev-parse", "--verify", "HEAD", check=False)
    assert result.returncode != 0


def test_a_missing_git_is_still_a_file_not_found_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "nothing-here"))
    with pytest.raises(FileNotFoundError):
        gitexec.run_git(tmp_path, "status")


# -- hooks and signing: off by default ------------------------------------------------------


def _refusing_hook(repo: Path, marker: Path, name: str = "pre-commit") -> None:
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / name
    hook.write_text(f"#!/bin/sh\necho ran >> {marker}\nexit 1\n")
    hook.chmod(0o755)


def _kb_with_a_file(tmp_path: Path) -> tuple[Path, GitBackend]:
    repo = init_repo(tmp_path / "kb")
    (repo / "wiki" / "people").mkdir(parents=True)
    (repo / "wiki" / "people" / "ada.md").write_text("one\n")
    return repo, GitBackend.open(repo)


def test_a_failing_pre_commit_hook_does_not_stop_a_scoped_commit(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    repo, backend = _kb_with_a_file(tmp_path)
    marker = tmp_path / "hook-ran"
    _refusing_hook(repo, marker)
    rev = backend.history.commit([NOTE], "add ada")
    assert git(repo, "rev-parse", "HEAD") == rev
    assert not marker.exists()


def test_a_failing_pre_commit_hook_does_not_stop_a_snapshot(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    repo, backend = _kb_with_a_file(tmp_path)
    marker = tmp_path / "hook-ran"
    _refusing_hook(repo, marker)
    point = backend.history.snapshot("snap")
    assert point is not None
    assert git(repo, "log", "--format=%s") == "snap"
    assert not marker.exists()


def test_a_global_hooks_path_does_not_stop_the_seed(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    hooks = tmp_path / "global-hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    git(tmp_path, "config", "--global", "core.hooksPath", str(hooks))
    git(tmp_path, "config", "--global", "user.name", "T")
    git(tmp_path, "config", "--global", "user.email", "t@example.invalid")
    kb = tmp_path / "fresh"
    kb.mkdir()
    (kb / "a.md").write_text("a\n")
    GitBackend.open(kb, initialize=True, seed_message="seed")
    assert git(kb, "log", "--format=%s") == "seed"


def _signing_that_always_fails(repo: Path) -> None:
    git(repo, "config", "commit.gpgsign", "true")
    git(repo, "config", "tag.gpgsign", "true")
    git(repo, "config", "gpg.program", "/usr/bin/false")


def test_a_signing_config_does_not_stop_a_commit(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    repo, backend = _kb_with_a_file(tmp_path)
    _signing_that_always_fails(repo)
    control = subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "control"],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    assert control.returncode != 0, "the signing config must really refuse a plain commit"
    backend.history.commit([NOTE], "add ada")
    assert git(repo, "log", "--format=%s") == "add ada"
    backend.history.snapshot("snap")  # nothing left to commit: still no signing attempt
    (repo / "wiki" / "people" / "ada.md").write_text("two\n")
    assert backend.history.snapshot("snap two") is not None


def test_tag_signing_is_off_for_what_the_runner_starts(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    repo, _ = _kb_with_a_file(tmp_path)
    _signing_that_always_fails(repo)
    git(repo, "config", "tag.forceSignAnnotated", "true")
    for key in ("tag.gpgsign", "tag.forceSignAnnotated", "commit.gpgsign"):
        got = gitexec.run_git(repo, "config", "--type=bool", "--get", key, text=True)
        assert got.stdout.strip() == "false", key
    hooks = gitexec.run_git(repo, "config", "--get", "core.hooksPath", text=True).stdout.strip()
    assert Path(hooks).is_dir() and not any(Path(hooks).iterdir())


def test_the_operators_hook_config_is_untouched_on_disk(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    repo, backend = _kb_with_a_file(tmp_path)
    git(repo, "config", "commit.gpgsign", "true")
    git(repo, "config", "gpg.program", "/usr/bin/false")
    backend.history.commit([NOTE], "add ada")
    assert git(repo, "config", "--local", "commit.gpgsign") == "true"
    assert git(repo, "config", "--local", "--get-all", "core.hooksPath", check=False) == ""


# -- the opt-in switch ------------------------------------------------------------------------


def test_with_the_switch_on_hooks_run(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    repo, backend = _kb_with_a_file(tmp_path)
    marker = tmp_path / "hook-ran"
    _refusing_hook(repo, marker)
    gitexec.set_hooks_and_signing(True)
    with pytest.raises(subprocess.CalledProcessError):
        backend.history.commit([NOTE], "add ada")
    assert marker.read_text().strip() == "ran"
    assert git(repo, "rev-parse", "--verify", "-q", "HEAD", check=False) == ""


def test_with_the_switch_on_signing_applies(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    repo, backend = _kb_with_a_file(tmp_path)
    _signing_that_always_fails(repo)
    gitexec.set_hooks_and_signing(True)
    with pytest.raises(subprocess.CalledProcessError):
        backend.history.commit([NOTE], "add ada")


def test_the_environment_switch_wins_over_the_config(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, backend = _kb_with_a_file(tmp_path)
    marker = tmp_path / "hook-ran"
    _refusing_hook(repo, marker)
    gitexec.set_hooks_and_signing(True)
    monkeypatch.setenv(gitexec.ENV_HOOKS_AND_SIGNING, "0")
    backend.history.commit([NOTE], "add ada")
    assert not marker.exists()
    monkeypatch.setenv(gitexec.ENV_HOOKS_AND_SIGNING, "1")
    assert gitexec.hooks_and_signing_enabled() is True
    monkeypatch.setenv(gitexec.ENV_HOOKS_AND_SIGNING, "maybe")
    with pytest.raises(ValueError):
        gitexec.hooks_and_signing_enabled()


def test_the_seed_honours_the_switch_too(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    git(tmp_path, "config", "--global", "user.name", "T")
    git(tmp_path, "config", "--global", "user.email", "t@example.invalid")
    hooks = tmp_path / "global-hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    git(tmp_path, "config", "--global", "core.hooksPath", str(hooks))
    kb = tmp_path / "fresh"
    kb.mkdir()
    (kb / "a.md").write_text("a\n")
    gitexec.set_hooks_and_signing(True)
    with pytest.raises(HistoryUnavailable) as raised:
        GitBackend.open(kb, initialize=True, seed_message="seed")
    assert raised.value.reason.startswith("git commit")
    assert not (kb / ".git").exists()


# -- the config key ---------------------------------------------------------------------------


def test_the_config_key_defaults_off_and_reads_a_boolean() -> None:
    assert resolve_storage_git_hooks_and_signing(None) is False
    assert resolve_storage_git_hooks_and_signing({}) is False
    assert resolve_storage_git_hooks_and_signing({"storage": {"git": {}}}) is False
    on = {"storage": {"git": {"hooks_and_signing": True}}}
    assert resolve_storage_git_hooks_and_signing(on) is True
    off = {"storage": {"git": {"hooks_and_signing": False}}}
    assert resolve_storage_git_hooks_and_signing(off) is False


@pytest.mark.parametrize("bad", ["yes", 1, None, "true"])
def test_the_config_key_refuses_a_non_boolean(bad: object) -> None:
    with pytest.raises(StorageConfigError, match="storage.git.hooks_and_signing"):
        resolve_storage_git_hooks_and_signing({"storage": {"git": {"hooks_and_signing": bad}}})


def test_opening_a_store_applies_the_config_key(tmp_path: Path) -> None:
    from athenaeum.storage.routing import open_store

    root = tmp_path / "knowledge"
    root.mkdir()
    open_store({"storage": {"git": {"hooks_and_signing": True}}}, root)
    assert gitexec.hooks_and_signing_enabled() is True
    open_store({}, root)
    assert gitexec.hooks_and_signing_enabled() is False


# -- no git subprocess in the storage package bypasses the runner -------------------------------


def test_no_storage_module_starts_git_except_through_the_runner() -> None:
    import ast

    package = Path(git_module.__file__).resolve().parents[1]
    runner = Path(gitexec.__file__).resolve()
    offenders: list[str] = []
    for path in sorted(package.rglob("*.py")):
        if path == runner:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            func = node.func
            owner = func.value
            if not (isinstance(owner, ast.Name) and owner.id == "subprocess"):
                continue
            if func.attr not in {"run", "Popen", "call", "check_call", "check_output"}:
                continue
            first = node.args[0] if node.args else None
            if isinstance(first, (ast.List, ast.Tuple)) and first.elts:
                head = first.elts[0]
                if isinstance(head, ast.Constant) and head.value == "git":
                    offenders.append(f"{path.relative_to(package)}:{node.lineno}")
    assert offenders == []
