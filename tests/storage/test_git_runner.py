# SPDX-License-Identifier: Apache-2.0
"""The one hardened git runner (athenaeum#3507).

Every git call in the storage seam has a timeout, no terminal, no standard
input, no prompts, a pinned locale, and runs with hooks and commit signing off
unless ``storage.git.hooks_and_signing`` turns them back on.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from athenaeum.config_core import StorageConfigError
from athenaeum.storage.backend import Key
from athenaeum.storage.backends import git as git_module
from athenaeum.storage.backends import gitexec
from athenaeum.storage.backends.git import GitBackend, HistoryUnavailable
from athenaeum.storage_settings import resolve_storage_git_hooks_and_signing
from tests.env_contract import require
from tests.storage.test_git_backend import clean_git_env, git, init_repo  # noqa: F401

NOTE = Key("pages", "people/ada.md")


@pytest.fixture(autouse=True)
def _runner_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(gitexec.ENV_HOOKS_AND_SIGNING, raising=False)
    gitexec._POLICY.clear()
    yield
    gitexec._POLICY.clear()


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
        # Roomy enough that a loaded machine starts the fake git (and it writes its
        # pidfile) before the timeout fires; the bound below moves with it and stays
        # far under the 30 s the grandchild would hold the pipes for.
        gitexec.run_git(tmp_path, "fetch", timeout=4)
    assert time.monotonic() - started < 12, "a grandchild held the pipes open"
    assert pidfile.exists(), "the fake git did not start inside the timeout"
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
    git(repo, "config", "push.gpgSign", "true")
    for key in ("tag.gpgsign", "tag.forceSignAnnotated", "commit.gpgsign", "push.gpgSign"):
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
    gitexec.set_repo_hooks_and_signing(repo, True)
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
    gitexec.set_repo_hooks_and_signing(repo, True)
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
    gitexec.set_repo_hooks_and_signing(repo, True)
    monkeypatch.setenv(gitexec.ENV_HOOKS_AND_SIGNING, "0")
    backend.history.commit([NOTE], "add ada")
    assert not marker.exists()
    monkeypatch.setenv(gitexec.ENV_HOOKS_AND_SIGNING, "1")
    assert gitexec.hooks_and_signing_enabled(repo) is True
    assert gitexec.hooks_and_signing_enabled(repo, False) is True
    monkeypatch.setenv(gitexec.ENV_HOOKS_AND_SIGNING, "maybe")
    with pytest.raises(ValueError):
        gitexec.hooks_and_signing_enabled(repo)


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
    with pytest.raises(HistoryUnavailable) as raised:
        GitBackend.open(kb, initialize=True, seed_message="seed", hooks_and_signing=True)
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


def _knowledge_repo(tmp_path: Path, name: str = "knowledge") -> tuple[Path, Path]:
    """A repository with a refusing pre-commit hook; returns (root, hook marker)."""
    root = tmp_path / name
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "T")
    (root / "wiki").mkdir()
    (root / "wiki" / "a.md").write_text("a\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init", "--no-verify")
    marker = tmp_path / f"{name}-hook-ran"
    _refusing_hook(root, marker)
    return root, marker


_ON = {"storage": {"git": {"hooks_and_signing": True}}}


@pytest.mark.usefixtures("clean_git_env")
def test_opening_a_store_applies_the_config_key(tmp_path: Path) -> None:
    from athenaeum.storage.routing import open_store

    root, marker = _knowledge_repo(tmp_path)
    store = open_store(_ON, root)
    (root / "wiki" / "a.md").write_text("b\n")
    with pytest.raises(subprocess.CalledProcessError):
        store.snapshot("opted in")
    assert marker.exists()


@pytest.mark.usefixtures("clean_git_env")
def test_a_store_opened_without_a_config_does_not_undo_anothers_opt_in(tmp_path: Path) -> None:
    # The sequence behind sync_lease, search and quarantine, which all call open_store(None).
    from athenaeum.storage.routing import open_store

    root, marker = _knowledge_repo(tmp_path)
    store = open_store(_ON, root)
    open_store(None, root / "wiki")
    open_store(None, root)
    (root / "wiki" / "a.md").write_text("b\n")
    with pytest.raises(subprocess.CalledProcessError):
        store.snapshot("still opted in")
    assert marker.exists()


@pytest.mark.usefixtures("clean_git_env")
def test_a_store_opened_without_a_config_inherits_nothing(tmp_path: Path) -> None:
    from athenaeum.storage.routing import open_store

    root, marker = _knowledge_repo(tmp_path)
    store = open_store(None, root)
    (root / "wiki" / "a.md").write_text("b\n")
    assert store.snapshot("default") is not None
    assert not marker.exists()


@pytest.mark.usefixtures("clean_git_env")
def test_two_stores_with_different_settings_stay_independent(tmp_path: Path) -> None:
    from athenaeum.storage.routing import open_store

    on_root, on_marker = _knowledge_repo(tmp_path, "on")
    off_root, off_marker = _knowledge_repo(tmp_path, "off")
    on_store = open_store(_ON, on_root)
    off_store = open_store({"storage": {"git": {"hooks_and_signing": False}}}, off_root)
    (on_root / "wiki" / "a.md").write_text("b\n")
    (off_root / "wiki" / "a.md").write_text("b\n")
    assert off_store.snapshot("off") is not None
    assert not off_marker.exists()
    with pytest.raises(subprocess.CalledProcessError):
        on_store.snapshot("on")
    assert on_marker.exists()


@pytest.mark.usefixtures("clean_git_env")
def test_the_facade_carries_the_setting_per_backend(tmp_path: Path) -> None:
    from athenaeum.storage.facade import open_store as facade_open_store

    root, marker = _knowledge_repo(tmp_path)
    other, other_marker = _knowledge_repo(tmp_path, "other")
    facade_open_store(_ON, root)
    facade_open_store(None, other)
    facade_open_store(None, root)  # opens with no config: records nothing
    assert gitexec.hooks_and_signing_enabled(root) is True
    assert gitexec.hooks_and_signing_enabled(other) is False
    backend = GitBackend.open(root, hooks_and_signing=True)
    assert backend.hooks_and_signing is True
    (root / "wiki" / "a.md").write_text("b\n")
    with pytest.raises(subprocess.CalledProcessError):
        backend.history.snapshot("x")
    assert marker.exists() and not other_marker.exists()


def test_a_tag_with_a_failing_signer_is_made_by_default_and_refused_when_opted_in(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    repo, backend = _kb_with_a_file(tmp_path)
    backend.history.commit([NOTE], "add ada")
    _signing_that_always_fails(repo)
    git(repo, "config", "tag.forceSignAnnotated", "true")
    gitexec.run_git(repo, "tag", "-a", "v1", "-m", "one")
    assert git(repo, "tag") == "v1"
    with pytest.raises(subprocess.CalledProcessError):
        gitexec.run_git(repo, "tag", "-a", "v2", "-m", "two", hooks_and_signing=True)


def test_a_push_is_not_signed_by_default(
    tmp_path: Path,
    clean_git_env: Path,  # noqa: F811
) -> None:
    repo, backend = _kb_with_a_file(tmp_path)
    backend.history.commit([NOTE], "add ada")
    remote = init_repo(tmp_path / "remote.git", bare=True)
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "config", "push.gpgSign", "true")
    git(repo, "config", "gpg.program", "/usr/bin/false")
    assert git_module.push_branch(repo, "main").ok


# -- the environment the child gets ------------------------------------------------------------


def test_a_caller_environment_cannot_loosen_the_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = tmp_path / "env.json"
    _fake_git(
        tmp_path,
        monkeypatch,
        "keys = ['GIT_TERMINAL_PROMPT', 'LC_ALL', 'GIT_ASKPASS', 'SSH_ASKPASS', 'EXTRA']\n"
        f"open({str(seen)!r}, 'w').write(json.dumps({{k: os.environ.get(k) for k in keys}}))\n",
    )
    gitexec.run_git(
        tmp_path,
        "status",
        env={
            "GIT_TERMINAL_PROMPT": "1",
            "LC_ALL": "de_DE.UTF-8",
            "GIT_ASKPASS": "/bin/x",
            "SSH_ASKPASS": "/bin/y",
            "EXTRA": "kept",
        },
    )
    got = json.loads(seen.read_text())
    assert got == {
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "EXTRA": "kept",
    }


def test_inherited_repository_variables_are_removed_but_a_callers_own_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = gitexec._SCRUBBED_ENV
    seen = tmp_path / "env.json"
    _fake_git(
        tmp_path,
        monkeypatch,
        f"names = {list(names)!r}\n"
        f"open({str(seen)!r}, 'w').write(json.dumps({{k: os.environ.get(k) for k in names}}))\n",
    )
    for name in names:
        monkeypatch.setenv(name, "/elsewhere")
    gitexec.run_git(tmp_path, "status", env={"GIT_INDEX_FILE": "/mine"})
    got = json.loads(seen.read_text())
    assert got.pop("GIT_INDEX_FILE") == "/mine"
    assert set(got.values()) == {None}
    assert "GIT_DIR" in names and "GIT_CEILING_DIRECTORIES" in names


def test_an_inherited_git_dir_does_not_redirect_a_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def make(name: str) -> tuple[Path, str]:
        repo = tmp_path / name
        repo.mkdir()
        git(repo, "init", "-q")
        git(
            repo,
            "-c",
            "user.name=x",
            "-c",
            "user.email=x@y",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            name,
        )
        return repo, git(repo, "rev-parse", "HEAD")

    a, head_a = make("a")
    b, _ = make("b")
    monkeypatch.setenv("GIT_DIR", str(b / ".git"))
    assert git_module.repo_head(a) == head_a


def test_fetch_and_push_get_the_network_timeout(tmp_path: Path) -> None:
    assert gitexec.NETWORK_TIMEOUT == 600
    repo = init_repo(tmp_path / "kb")
    timeouts: dict[str, float | None] = {}
    real = git_module.run_git

    def spy(where, *args, **kwargs):  # type: ignore[no-untyped-def]
        timeouts[args[0]] = kwargs.get("timeout")
        return real(where, *args, **kwargs)

    import athenaeum.storage.backends.git as module

    original = module.run_git
    module.run_git = spy  # type: ignore[assignment]
    try:
        with pytest.raises(subprocess.CalledProcessError):
            git_module.fetch_remote_branch(repo, "main")
        git_module.push_branch(repo, "main")
    finally:
        module.run_git = original
    assert timeouts["fetch"] == 600 and timeouts["push"] == 600


def test_the_child_is_handed_dev_null_even_when_the_parents_stdin_is_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under pytest's capture the parent's fd 0 is already /dev/null, which would hide a
    # runner that forgot to close stdin. Put a pipe holding data on fd 0 for the call.
    seen = tmp_path / "stdin.json"
    _fake_git(
        tmp_path,
        monkeypatch,
        "report = {\n"
        "    'read': os.read(0, 16).decode(),\n"
        "    'devnull': os.fstat(0).st_rdev == os.stat(os.devnull).st_rdev,\n"
        "}\n"
        f"open({str(seen)!r}, 'w').write(json.dumps(report))\n",
    )
    saved = os.dup(0)
    read_end, write_end = os.pipe()
    os.write(write_end, b"secret-from-parent")
    os.dup2(read_end, 0)
    try:
        gitexec.run_git(tmp_path, "status")
    finally:
        os.dup2(saved, 0)
        for fd in (saved, read_end, write_end):
            os.close(fd)
    assert json.loads(seen.read_text()) == {"read": "", "devnull": True}


# -- one git for many reads (athenaeum#4504) ------------------------------------------------


def test_the_object_reader_times_out_kills_git_and_starts_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_git(
        tmp_path,
        monkeypatch,
        "sys.stdout.write('partial'); sys.stdout.flush(); time.sleep(30)",
    )
    started: list[subprocess.Popen[bytes]] = []
    real = subprocess.Popen

    def recording(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        started.append(real(argv, **kwargs))  # type: ignore[call-overload]
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", recording)
    with gitexec.ObjectReader(tmp_path, timeout=0.5) as reader:
        for _ in range(2):
            with pytest.raises(gitexec.GitTimeoutError) as raised:
                reader.read(b"0" * 40)
            assert raised.value.command == "git cat-file --batch"
            assert started[-1].returncode == -signal.SIGKILL
    assert len(started) == 2


def test_the_object_reader_times_out_on_a_git_that_never_stops_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_git(
        tmp_path,
        monkeypatch,
        "until = time.monotonic() + 5\n"
        "while time.monotonic() < until: os.write(1, b'more\\n')",
    )
    # As when git writes faster than it is read: there is always something to read.
    monkeypatch.setattr(gitexec.selectors.DefaultSelector, "select", lambda *a: ["ready"])
    with gitexec.ObjectReader(tmp_path, timeout=0.5) as reader:
        with pytest.raises(gitexec.GitTimeoutError):
            reader.read(b"0" * 40)


def test_the_object_reader_gives_nothing_for_a_git_that_exits_during_a_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_git(tmp_path, monkeypatch, "os.read(0, 1); os.write(1, b'0' * 40 + b' blob 9\\npart')")
    with gitexec.ObjectReader(tmp_path, timeout=20) as reader:
        assert reader.read(b"0" * 40) is None
        assert reader._proc is None  # the next read starts another


def test_the_object_reader_gives_nothing_for_a_git_that_exited_before_a_request(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    oid = gitexec.run_git(repo, "hash-object", "-w", "--stdin", input=b"kept\n").stdout.strip()
    with gitexec.ObjectReader(repo) as reader:
        assert reader.read(oid) == b"kept\n"
        assert reader._proc is not None
        reader._proc.kill()
        reader._proc.wait()
        assert reader.read(oid) is None
        assert reader.read(oid) == b"kept\n"  # from a new git


def test_interrupting_the_object_reader_kills_git_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_git(tmp_path, monkeypatch, "time.sleep(30)")

    def interrupted(self: object, timeout: float | None = None) -> None:
        raise KeyboardInterrupt

    with gitexec.ObjectReader(tmp_path) as reader:
        proc = reader._start()
        monkeypatch.setattr(gitexec.selectors.DefaultSelector, "select", interrupted)
        with pytest.raises(KeyboardInterrupt):
            reader.read(b"0" * 40)
        monkeypatch.undo()
        assert proc.returncode == -signal.SIGKILL  # before the reader is closed


def test_the_object_reader_starts_git_like_the_runner_and_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "repo")
    oid = gitexec.run_git(repo, "hash-object", "-w", "--stdin", input=b"kept\n").stdout.strip()
    started: list[tuple[subprocess.Popen[bytes], dict[str, object]]] = []
    real = subprocess.Popen

    def recording(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        proc = real(argv, **kwargs)  # type: ignore[call-overload]
        started.append((proc, {"options": argv[1 : argv.index("cat-file")], **kwargs}))
        return proc

    gitexec.run_git(repo, "cat-file", "-t", oid.decode())
    monkeypatch.setattr(subprocess, "Popen", recording)
    gitexec.run_git(repo, "cat-file", "-t", oid.decode())
    with gitexec.ObjectReader(repo) as reader:
        assert reader.read(oid) == b"kept\n" == reader.read(oid)
        assert reader.read(b"0" * 40) is None  # no such object: git goes on
        assert reader.read(oid) == b"kept\n"
    (_, runner), (proc, ours) = started
    differs = [k for k in ("options", "env", "start_new_session") if ours[k] != runner[k]]
    assert differs == []
    assert proc.returncode == 0  # ended by itself, not killed


def test_the_object_reader_is_never_started_for_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("git was started"))
    with gitexec.ObjectReader(tmp_path):
        pass


# -- no git subprocess in the storage package bypasses the runner -------------------------------


_PROCESS_STARTERS = {
    "run",
    "Popen",
    "call",
    "check_call",
    "check_output",
    "getoutput",
    "getstatusoutput",
}
_OS_STARTERS = {
    "system",
    "popen",
    "posix_spawn",
    "posix_spawnp",
    "execl",
    "execle",
    "execlp",
    "execlpe",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
}


#: ``athenaeum.storage.local`` entry points that start a process (they refuse git by name,
#: but a storage module must not lean on that: the scanner flags them like subprocess).
_LOCAL_STARTERS = {"run", "spawn"}


def _git_start_sites(source: str) -> list[int]:
    """Line numbers where *source* starts a process that may be git (or cannot be told apart)."""
    import ast

    tree = ast.parse(source)
    imported: set[str] = set()
    os_imported: set[str] = set()
    literal_heads: dict[str, str | None] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            imported |= {a.asname or a.name for a in node.names if a.name in _PROCESS_STARTERS}
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            os_imported |= {a.asname or a.name for a in node.names if a.name in _OS_STARTERS}
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.List, ast.Tuple)):
            elts = node.value.elts
            head = elts[0] if elts else None
            value = head.value if isinstance(head, ast.Constant) else None
            for target in node.targets:
                if isinstance(target, ast.Name):
                    literal_heads[target.id] = value if isinstance(value, str) else None

    def mentions_git(arg: ast.AST | None) -> bool:
        if arg is None:
            return True  # nothing to read the command from
        if isinstance(arg, (ast.List, ast.Tuple)):
            head = arg.elts[0] if arg.elts else None
            return not (
                isinstance(head, ast.Constant)
                and isinstance(head.value, str)
                and head.value != "git"
                and "git" not in head.value
            )
        if isinstance(arg, ast.Constant):
            return isinstance(arg.value, str) and "git" in arg.value
        if isinstance(arg, ast.Name) and arg.id in literal_heads:
            head_value = literal_heads[arg.id]
            return head_value is None or "git" in head_value
        return True  # built at run time: cannot be shown not to be git

    sites = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        starter = (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and (
                (func.value.id == "subprocess" and func.attr in _PROCESS_STARTERS)
                or (func.value.id == "os" and func.attr in _OS_STARTERS)
                or (func.value.id == "local" and func.attr in _LOCAL_STARTERS)
            )
        ) or (isinstance(func, ast.Name) and func.id in imported | os_imported)
        if not starter:
            continue
        kw = {k.arg: k.value for k in node.keywords}
        first = node.args[0] if node.args else kw.get("args")
        if mentions_git(first):
            sites.append(node.lineno)
    return sites


#: ``local.run`` takes any argv and refuses ``git`` itself (``REFUSED_TOOLS``).
_STARTS_NO_GIT = {"local.py"}


def test_no_storage_module_starts_git_except_through_the_runner() -> None:
    package = Path(git_module.__file__).resolve().parents[1]
    runner = Path(gitexec.__file__).resolve()
    offenders = [
        f"{path.relative_to(package)}:{line}"
        for path in sorted(package.rglob("*.py"))
        if path != runner and path.name not in _STARTS_NO_GIT
        for line in _git_start_sites(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


@pytest.mark.parametrize(
    "snippet",
    [
        "import subprocess\nsubprocess.run(['git', 'status'])",
        "import subprocess\ncmd = ['git', 'status']\nsubprocess.run(cmd)",
        "import subprocess\ncmd = ('git', *args)\nsubprocess.check_output(cmd)",
        "import subprocess\nsubprocess.run(args=['git', 'status'])",
        "import subprocess\nsubprocess.run(build())",
        "from subprocess import run\nrun(['git', 'status'])",
        "from subprocess import Popen as P\nP(['git', 'status'])",
        "import os\nos.system('git status')",
        "import os\nos.execvp('git', ['git', 'status'])",
        "import os\nos.posix_spawn('/usr/bin/git', ['git'], {})",
        "import os\nos.popen('git log')",
        "from athenaeum.storage import local\nlocal.run(['git', 'status'])",
        "from athenaeum.storage import local\nlocal.run(build())",
        "from athenaeum.storage import local\nlocal.spawn(['git', 'fetch'])",
    ],
)
def test_the_guard_catches_every_way_to_start_git(snippet: str) -> None:
    assert _git_start_sites(snippet) != []


def test_the_guard_leaves_alone_a_command_that_is_not_git() -> None:
    assert _git_start_sites("import subprocess\nsubprocess.run(['sysctl', '-n', 'x'])") == []
    assert _git_start_sites("local.run(['sysctl', '-n', 'x'])") == []


# -- the per-root setting is found by identity (athenaeum#3505) ---------------------------


def test_the_setting_of_a_root_applies_under_a_symlinked_spelling_of_it(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    (root / "wiki" / "people").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(root, target_is_directory=True)
    gitexec.set_repo_hooks_and_signing(root, True)
    assert gitexec.hooks_and_signing_enabled(tmp_path / "alias") is True
    assert gitexec.hooks_and_signing_enabled(tmp_path / "alias" / "wiki" / "people") is True
    assert gitexec.hooks_and_signing_enabled(tmp_path) is False
    gitexec.set_repo_hooks_and_signing(tmp_path / "alias", None)  # forgotten by any spelling
    assert gitexec.hooks_and_signing_enabled(root) is False


def test_the_setting_of_a_root_applies_under_a_case_alias_of_it(tmp_path: Path) -> None:
    """A registry keyed on the path's text missed ``/x/KB`` for the root ``/x/kb``, so the
    store's own setting silently did not apply to git run through the alias."""
    require("case_folding_volume")
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    gitexec.set_repo_hooks_and_signing(root, True)
    assert gitexec.hooks_and_signing_enabled(tmp_path / "KB") is True
    assert gitexec.hooks_and_signing_enabled(tmp_path / "Kb" / "WIKI") is True
    assert gitexec.hooks_and_signing_enabled(tmp_path / "kb2") is False


@pytest.mark.parametrize("outer_first", [True, False])
def test_the_nearest_registered_root_decides(tmp_path: Path, outer_first: bool) -> None:
    outer, inner = tmp_path / "outer", tmp_path / "outer" / "nested"
    (inner / "deep").mkdir(parents=True)
    order = [(outer, True), (inner, False)]
    for root, enabled in order if outer_first else reversed(order):
        gitexec.set_repo_hooks_and_signing(root, enabled)
    assert gitexec.hooks_and_signing_enabled(inner / "deep") is False
    assert gitexec.hooks_and_signing_enabled(inner) is False
    assert gitexec.hooks_and_signing_enabled(outer) is True


def test_a_nested_path_inherits_a_registered_parent_root(tmp_path: Path) -> None:
    """The ancestor walk in ``_registered``: only the parent is registered, and a path
    below it (however deep, and not itself a registered root) takes its setting."""
    parent = tmp_path / "kb"
    (parent / "wiki" / "people" / "deep").mkdir(parents=True)
    sibling = tmp_path / "other"
    sibling.mkdir()
    gitexec.set_repo_hooks_and_signing(parent, True)
    assert gitexec._registered(parent / "wiki") is True
    assert gitexec.hooks_and_signing_enabled(parent / "wiki" / "people" / "deep") is True
    gitexec.set_repo_hooks_and_signing(parent, False)
    assert gitexec.hooks_and_signing_enabled(parent / "wiki" / "people") is False
    assert gitexec._registered(parent / "wiki") is False  # registered False, not "unset"
    assert gitexec._registered(sibling) is None
    gitexec.set_repo_hooks_and_signing(parent, None)
    assert gitexec._registered(parent / "wiki") is None


def test_a_lookup_that_fails_is_an_error_not_the_default_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Out of descriptors is not "no root registered": the opted-in setting would be
    silently dropped. A root that may not be traversed is simply not a match."""
    import errno

    root = tmp_path / "kb"
    root.mkdir()
    gitexec.set_repo_hooks_and_signing(root, True)

    def exhausted(*_: object) -> bool:
        raise OSError(errno.EMFILE, "Too many open files")

    def forbidden(*_: object) -> bool:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(gitexec.paths, "is_within_path", exhausted)
    with pytest.raises(OSError, match="Too many open files"):
        gitexec.hooks_and_signing_enabled(root)
    monkeypatch.setattr(gitexec.paths, "is_within_path", forbidden)
    assert gitexec.hooks_and_signing_enabled(root) is False
