# SPDX-License-Identifier: Apache-2.0
"""What migrating ``athenaeum init`` onto the storage package needs (athenaeum#3493).

A seeded open on a fresh root, empty-directory create and remove-if-empty on the
backend and the facade, ``open_store`` without the ``excluded/`` directory, and the
full git command (plus whether the identity fallback was tried) on a failure.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum.request_context import Caller, acting_as
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.backend import Capabilities, ConflictError, Key
from athenaeum.storage.backends.files import FilesBackend
from athenaeum.storage.backends.git import (
    GitBackend,
    HistoryUnavailable,
    InitResult,
)
from athenaeum.storage.backends.memory import MemoryBackend
from athenaeum.storage.facade import CapabilityError, open_store
from athenaeum.storage.routing import Ref
from tests.storage.facade_support import RecordingAuthorizer, _store_locations  # noqa: F401
from tests.storage.test_git_backend import git


@pytest.fixture
def clean_git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A git environment of its own: empty global config, no identity, no inherited hooks."""
    home = tmp_path / "home"
    home.mkdir()
    gitconfig = home / "gitconfig"
    gitconfig.write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in (
        "GIT_CONFIG_COUNT",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "EMAIL",
    ):
        monkeypatch.delenv(name, raising=False)
    return gitconfig


def _log(root: Path) -> list[str]:
    return git(root, "log", "--format=%s").splitlines()


# -- 1. a seeded open on a fresh root -----------------------------------------------


def test_open_with_a_seed_message_makes_the_repository_and_its_first_commit(
    tmp_path: Path, clean_git_env: Path
) -> None:
    git(tmp_path, "config", "--global", "user.name", "T")
    git(tmp_path, "config", "--global", "user.email", "t@example.invalid")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    backend = GitBackend.open(fresh, initialize=True, seed_message="seed it")
    assert _log(fresh) == ["seed it"]
    assert backend.init_result == InitResult(created=True, identity_fallback=False)
    assert backend.history.head() is not None


def test_a_seeded_open_commits_what_the_root_already_holds(
    tmp_path: Path, clean_git_env: Path
) -> None:
    git(tmp_path, "config", "--global", "user.name", "T")
    git(tmp_path, "config", "--global", "user.email", "t@example.invalid")
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "keep.md").write_text("mine\n")
    GitBackend.open(kb, initialize=True, seed_message="seed it")
    assert git(kb, "ls-files") == "keep.md"


def test_a_seeded_open_without_an_identity_records_the_fallback(
    tmp_path: Path, clean_git_env: Path
) -> None:
    # useConfigOnly: git must not invent an identity from the host's user database.
    git(tmp_path, "config", "--global", "user.useConfigOnly", "true")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    backend = GitBackend.open(fresh, initialize=True, seed_message="seed it")
    assert backend.init_result == InitResult(created=True, identity_fallback=True)
    assert _log(fresh) == ["seed it"]


def test_a_seeded_open_that_fails_leaves_no_repository(
    tmp_path: Path, clean_git_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # signing is off unless the operator opts in, so opt in to make the commit fail
    monkeypatch.setenv("ATHENAEUM_GIT_HOOKS_AND_SIGNING", "1")
    git(tmp_path, "config", "--global", "user.name", "T")
    git(tmp_path, "config", "--global", "user.email", "t@example.invalid")
    git(tmp_path, "config", "--global", "commit.gpgsign", "true")
    git(tmp_path, "config", "--global", "gpg.program", "false")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    with pytest.raises(HistoryUnavailable):
        GitBackend.open(fresh, initialize=True, seed_message="seed it")
    assert not (fresh / ".git").exists()


def test_a_seeded_open_over_an_existing_repository_changes_nothing(
    tmp_path: Path, clean_git_env: Path
) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    git(kb, "init", "-q")
    backend = GitBackend.open(kb, initialize=True, seed_message="seed it")
    assert backend.init_result is None
    assert git(kb, "rev-parse", "--verify", "-q", "HEAD", check=False) == ""


def test_a_seed_message_without_initialize_is_refused(tmp_path: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    git(kb, "init", "-q")
    with pytest.raises(ValueError, match="initialize"):
        GitBackend.open(kb, seed_message="seed it")


def test_open_store_seeds_the_knowledge_root_in_one_step(
    tmp_path: Path, clean_git_env: Path
) -> None:
    git(tmp_path, "config", "--global", "user.name", "T")
    git(tmp_path, "config", "--global", "user.email", "t@example.invalid")
    root = tmp_path / "kb"
    store = open_store(None, root, create=True, seed_message="seed it")
    assert _log(root) == ["seed it"]
    assert store.init_result("wiki-markdown-embedded") == InitResult(created=True)
    assert store.init_result("excluded") is None


def test_open_store_without_a_seed_message_makes_a_bare_repository(
    tmp_path: Path, clean_git_env: Path
) -> None:
    root = tmp_path / "kb"
    open_store(None, root, create=True)
    assert git(root, "rev-parse", "--verify", "-q", "HEAD", check=False) == ""


# -- 3. empty directories ---------------------------------------------------------------


def test_the_files_backend_creates_and_removes_an_empty_directory(tmp_path: Path) -> None:
    backend = FilesBackend(tmp_path)
    assert backend.capabilities.directories is True
    key = Key("raw", "sessions")
    assert backend.ensure_dir(key) is True
    assert (tmp_path / "raw" / "sessions").is_dir()
    assert backend.ensure_dir(key) is False
    assert backend.remove_empty_dir(key) is True
    assert not (tmp_path / "raw" / "sessions").exists()
    assert (tmp_path / "raw").is_dir()  # the parent it made stays: it is not this key's
    assert backend.remove_empty_dir(key) is False


def test_remove_empty_dir_refuses_a_directory_with_anything_in_it(tmp_path: Path) -> None:
    backend = FilesBackend(tmp_path)
    backend.ensure_dir(Key("raw", "sessions"))
    backend.put(Key("raw", "sessions/note.txt"), b"x")
    with pytest.raises(ConflictError, match="not empty"):
        backend.remove_empty_dir(Key("raw", "sessions"))
    assert (tmp_path / "raw" / "sessions" / "note.txt").read_bytes() == b"x"
    backend.ensure_dir(Key("raw", "sessions/deeper"))
    backend.delete(Key("raw", "sessions/note.txt"))
    with pytest.raises(ConflictError, match="not empty"):
        backend.remove_empty_dir(Key("raw", "sessions"))


def test_ensure_dir_refuses_a_file_in_the_way(tmp_path: Path) -> None:
    backend = FilesBackend(tmp_path)
    backend.put(Key("raw", "sessions"), b"a file")
    with pytest.raises(ConflictError):
        backend.ensure_dir(Key("raw", "sessions"))
    with pytest.raises(ConflictError):
        backend.ensure_dir(Key("raw", "sessions/inner"))


def test_the_git_backend_declares_directories(tmp_path: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    backend = GitBackend.open(kb, initialize=True)
    assert backend.capabilities.directories is True
    assert backend.ensure_dir(Key("raw", "auto-memory")) is True
    assert (kb / "raw" / "auto-memory").is_dir()


def test_the_memory_backend_declares_no_directories() -> None:
    assert MemoryBackend().capabilities.directories is False
    assert Capabilities().directories is False


def test_facade_ensure_dir_and_remove_empty_dir(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    with acting_as(Caller.system("cli")):
        store = open_store(None, root, create=True, create_surfaces=False)
        ref = Ref("raw", "sessions")
        assert store.ensure_dir(ref) is True
        assert store.ensure_dir(ref) is False
        assert (root / "raw" / "sessions").is_dir()
        store.put(Ref("raw", "sessions/a.txt"), b"x")
        with pytest.raises(ConflictError):
            store.remove_empty_dir(ref)
        store.delete(Ref("raw", "sessions/a.txt"))
        assert store.remove_empty_dir(ref) is True
        assert not (root / "raw" / "sessions").exists()
        assert store.remove_empty_dir(ref) is False


def test_facade_directory_ops_go_through_the_authorizer(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    allow = RecordingAuthorizer()
    with acting_as(Caller.system("cli")):
        store = open_store(None, root, create=True, authorizer=allow)
        store.ensure_dir(Ref("raw", "sessions"))
        store.remove_empty_dir(Ref("raw", "sessions"))
    assert [(op, loc) for _, op, loc in allow.asked] == [
        ("put", "wiki-markdown-embedded"),
        ("delete", "wiki-markdown-embedded"),
    ]

    deny = RecordingAuthorizer(deny_all=True)
    with acting_as(Caller.system("cli")):
        store = open_store(None, root, authorizer=deny)
        with pytest.raises(AccessDenied):
            store.ensure_dir(Ref("raw", "denied"))
        assert not (root / "raw" / "denied").exists()
        (root / "raw" / "kept").mkdir(parents=True)
        with pytest.raises(AccessDenied):
            store.remove_empty_dir(Ref("raw", "kept"))
        assert (root / "raw" / "kept").is_dir()


def test_facade_refuses_directories_on_a_location_that_declares_none(tmp_path: Path) -> None:
    config = {
        "storage": {
            "history": "none",
            "adapters": {
                "scratch": {
                    "backend": "memory",
                    "surface_root": "scratch",
                    "corpus_policy": {
                        "embedded": False,
                        "recallable": False,
                        "merge_eligible": False,
                    },
                }
            },
            "mapping": {"scratchy": "scratch"},
        }
    }
    with acting_as(Caller.system("cli")):
        store = open_store(config, tmp_path / "kb", create=True)
        with pytest.raises(CapabilityError, match="directories"):
            store.ensure_dir(Ref("pages", "x", "scratchy"))


# -- 4. open without excluded/ -----------------------------------------------------------


def test_open_store_creates_the_excluded_directory_by_default(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    open_store(None, root, create=True)
    assert (root / "excluded").is_dir()


def test_open_store_can_create_only_the_knowledge_root(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    store = open_store(None, root, create=True, create_surfaces=False)
    # The repository and the store's marker, which opening writes (athenaeum#3646).
    assert sorted(p.name for p in root.iterdir()) == [".git", "athenaeum.yaml"]
    with acting_as(Caller.system("cli")):
        assert store.list("pages", location="excluded") == []


# -- 5. the full git command in a failure ------------------------------------------------


def _fail_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str) -> None:
    """Put a ``git`` first on PATH that fails *verb* and defers to the real one otherwise."""
    import shutil

    real = shutil.which("git")
    assert real
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        f'  if [ "$a" = {verb} ]; then echo "fatal: simulated {verb} failure" >&2; exit 1; fi\n'
        "done\n"
        f'exec "{real}" "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{__import__('os').environ['PATH']}")


def test_a_failure_names_the_full_git_command(
    tmp_path: Path, clean_git_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fail_git(tmp_path, monkeypatch, "add")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    with pytest.raises(HistoryUnavailable) as raised:
        GitBackend.open(fresh, initialize=True, seed_message="seed it")
    assert raised.value.reason == "git add . failed: fatal: simulated add failure"
    assert raised.value.identity_fallback_tried is False
    assert not (fresh / ".git").exists()


def test_a_failure_after_the_identity_fallback_says_it_was_tried(
    tmp_path: Path, clean_git_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No identity anywhere: the first commit fails on identity, the fallback is set,
    # and the retry fails too because commit now fails for another reason.
    import shutil

    real = shutil.which("git")
    assert real
    bindir = tmp_path / "bin"
    bindir.mkdir()
    counter = tmp_path / "commits"
    wrapper = bindir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = commit ]; then\n'
        f'    if [ -e "{counter}" ]; then echo "fatal: retry refused" >&2; exit 1; fi\n'
        f'    : > "{counter}"\n'
        '    echo "Please tell me who you are: user.name" >&2; exit 128\n'
        "  fi\n"
        "done\n"
        f'exec "{real}" "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{__import__('os').environ['PATH']}")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    with pytest.raises(HistoryUnavailable) as raised:
        GitBackend.open(fresh, initialize=True, seed_message="seed it")
    assert raised.value.identity_fallback_tried is True
    assert raised.value.reason.startswith("git commit -q --allow-empty -m seed it failed")
    assert not (fresh / ".git").exists()


def test_initialize_failure_names_the_full_command_too(
    tmp_path: Path, clean_git_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.storage.test_git_backend import _history, _kb

    kb = _kb(tmp_path)
    history = _history(kb)
    _fail_git(tmp_path, monkeypatch, "add")
    with pytest.raises(HistoryUnavailable) as raised:
        history.initialize(seed_message="seed it")
    assert raised.value.reason.startswith("git add . failed")


def test_git_init_failure_is_reported_as_a_plain_git_command(
    tmp_path: Path, clean_git_env: Path
) -> None:
    exc = subprocess.CalledProcessError(
        1,
        ["git", "-c", "core.hooksPath=/dev/null", "config", "--local", "user.name", "A"],
        b"",
        b"boom",
    )
    from athenaeum.storage.backends.git import _failure_reason

    assert _failure_reason(exc) == "git config --local user.name A failed: boom"


# -- file modes (operator ruling 2026-11-29: keep 0644 for init-written namespaces) -----


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_namespace_modes_give_init_written_files_ordinary_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    old = os.umask(0o022)
    try:
        root = tmp_path / "kb"
        with acting_as(Caller.system("cli")):
            store = open_store(
                None,
                root,
                create=True,
                create_surfaces=False,
                namespace_modes={"pages": 0o666, "raw": 0o666},
            )
            store.put(Ref("pages", "a.md"), b"x")
            store.put(Ref("raw", "r.txt"), b"x")
            store.put(Ref("ledgers", "_e.jsonl"), b"x")
        assert _mode(root / "wiki" / "a.md") == 0o644
        assert _mode(root / "raw" / "r.txt") == 0o644
        # a namespace not named keeps the default
        assert _mode(next(p for p in root.rglob("_e.jsonl"))) == 0o600
    finally:
        os.umask(old)


def test_the_default_mode_stays_0600_for_other_writers(tmp_path: Path) -> None:
    import os

    old = os.umask(0o022)
    try:
        root = tmp_path / "kb"
        with acting_as(Caller.system("cli")):
            store = open_store(None, root, create=True)
            store.put(Ref("pages", "a.md"), b"x")
            store.put(Ref("raw", "r.txt"), b"x")
        assert _mode(root / "wiki" / "a.md") == 0o600
        assert _mode(root / "raw" / "r.txt") == 0o600
    finally:
        os.umask(old)


def test_namespace_modes_refuses_an_unknown_namespace(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="may name only"):
        open_store(None, tmp_path / "kb", create=True, namespace_modes={"nope": 0o666})


# -- seed() and the rollback ownership rule ------------------------------------------------


def _identity(tmp_path: Path) -> None:
    git(tmp_path, "config", "--global", "user.name", "T")
    git(tmp_path, "config", "--global", "user.email", "t@example.invalid")


def test_seed_commits_the_scaffold_written_after_an_unseeded_open(
    tmp_path: Path, clean_git_env: Path
) -> None:
    _identity(tmp_path)
    root = tmp_path / "kb"
    with acting_as(Caller.system("cli")):
        store = open_store(None, root, create=True, create_surfaces=False)
        store.put(Ref("pages", "a.md"), b"x")
        store.ensure_dir(Ref("raw", "sessions"))
        result = store.history("wiki-markdown-embedded").seed("Initialize knowledge directory")
    assert result == InitResult(created=True, identity_fallback=False)
    assert _log(root) == ["Initialize knowledge directory"]  # one commit, scaffold included
    assert "wiki/a.md" in git(root, "ls-files").splitlines()


def test_seed_does_nothing_when_head_already_has_a_commit(
    tmp_path: Path, clean_git_env: Path
) -> None:
    _identity(tmp_path)
    kb = tmp_path / "kb"
    kb.mkdir()
    backend = GitBackend.open(kb, initialize=True, seed_message="first")
    (kb / "later.md").write_text("x")
    assert backend.history.seed("second") is None
    assert _log(kb) == ["first"]
    assert git(kb, "status", "--porcelain") == "?? later.md"


def test_seed_without_an_identity_uses_the_fallback(tmp_path: Path, clean_git_env: Path) -> None:
    git(tmp_path, "config", "--global", "user.useConfigOnly", "true")
    kb = tmp_path / "kb"
    kb.mkdir()
    backend = GitBackend.open(kb, initialize=True)
    assert backend.history.seed("seed") == InitResult(created=True, identity_fallback=True)


def test_a_failed_seed_raises_and_keeps_the_repository_for_the_opener_to_roll_back(
    tmp_path: Path, clean_git_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    backend = GitBackend.open(kb, initialize=True)
    _fail_git(tmp_path, monkeypatch, "add")
    with pytest.raises(HistoryUnavailable) as raised:
        backend.history.seed("seed")
    assert raised.value.reason.startswith("git add . failed")
    assert (kb / ".git").exists()
    assert backend.history.discard_created_repository() is True
    assert not (kb / ".git").exists()


def test_rollback_removes_a_repository_this_open_created(
    tmp_path: Path, clean_git_env: Path
) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "keep.txt").write_text("mine")
    backend = GitBackend.open(kb, initialize=True)
    assert backend.init_result is not None
    assert backend.history.discard_created_repository() is True
    assert not (kb / ".git").exists()
    assert (kb / "keep.txt").read_text() == "mine"


def test_rollback_never_removes_a_repository_that_was_already_there(
    tmp_path: Path, clean_git_env: Path
) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    git(kb, "init", "-q")
    (kb / ".git" / "marker").write_text("keep")
    backend = GitBackend.open(kb, initialize=True)
    assert backend.init_result is None
    assert backend.history.discard_created_repository() is False
    assert (kb / ".git" / "marker").read_text() == "keep"
    plain = GitBackend.open(kb)
    assert plain.history.discard_created_repository() is False
    assert (kb / ".git").exists()


def test_the_facade_gates_seed_and_rollback(tmp_path: Path, clean_git_env: Path) -> None:
    _identity(tmp_path)
    root = tmp_path / "kb"
    allow = RecordingAuthorizer()
    with acting_as(Caller.system("cli")):
        store = open_store(None, root, create=True, create_surfaces=False, authorizer=allow)
        store.history("wiki-markdown-embedded").seed("s")
        store.history("wiki-markdown-embedded").discard_created_repository()
    assert [op for _, op, _ in allow.asked] == ["history.commit", "history.commit"]
    assert not (root / ".git").exists()

    deny = RecordingAuthorizer(deny_all=True)
    root2 = tmp_path / "kb2"
    with acting_as(Caller.system("cli")):
        store2 = open_store(None, root2, create=True, create_surfaces=False)
    store2._authorizer = deny
    with acting_as(Caller.system("cli")):
        with pytest.raises(AccessDenied):
            store2.history("wiki-markdown-embedded").discard_created_repository()
    assert (root2 / ".git").exists()


# -- review fixes: screening hold, rollback guards, mode limits ---------------------------

from tests.storage import test_screening as screening  # noqa: E402


@pytest.fixture
def owner() -> Any:
    with acting_as(Caller.system("cli")):
        yield


def _held_drop(root: Path) -> None:
    (root / "raw" / "dropped").mkdir(parents=True)
    (root / "raw" / "dropped" / "x.md").write_text(screening.NOTE)


def test_seed_leaves_a_held_raw_file_out_of_the_first_commit(tmp_path: Path, owner: Any) -> None:
    store, root, _remote = screening.git_store(tmp_path, classifier=screening.SentinelClassifier())
    _held_drop(root)
    store.raw.put("sessions/ok.md", b"- a screened note\n")
    assert store.raw.unadopted() == ["dropped/x.md"]
    store.history("wiki-markdown-embedded").seed("seed")
    assert "raw/dropped/x.md" not in git(root, "ls-tree", "-r", "--name-only", "HEAD")
    assert "raw/sessions/ok.md" in git(root, "ls-tree", "-r", "--name-only", "HEAD")
    assert screening.PRIVATE.encode() not in screening.all_git_objects(root)
    assert (root / "raw" / "dropped" / "x.md").read_text() == screening.NOTE


def test_seed_at_open_is_refused_while_screening_is_configured(tmp_path: Path, owner: Any) -> None:
    root = tmp_path / "kb"
    _held_drop(root)
    with pytest.raises(ValueError, match="history\\(\\.\\.\\.\\)\\.seed"):
        open_store(
            screening.config(history="git"),
            root,
            create=True,
            seed_message="seed",
            classifier=screening.SentinelClassifier(),
            cache_dir=tmp_path / "cache",
        )
    assert not (root / ".git").exists()


def test_a_backend_seed_at_open_is_refused_while_a_raw_hold_is_registered(
    tmp_path: Path,
) -> None:
    from athenaeum.storage.backends.git import set_raw_hold

    kb = tmp_path / "kb"
    kb.mkdir()
    set_raw_hold(kb, lambda repo, changed: [])
    try:
        with pytest.raises(ValueError, match="raw hold"):
            GitBackend.open(kb, initialize=True, seed_message="seed")
    finally:
        set_raw_hold(kb, None)
    assert not (kb / ".git").exists()


def test_rollback_is_refused_once_commits_follow_the_seed(
    tmp_path: Path, clean_git_env: Path
) -> None:
    _identity(tmp_path)
    kb = tmp_path / "kb"
    kb.mkdir()
    backend = GitBackend.open(kb, initialize=True)
    backend.history.seed("seed")
    assert backend.history.discard_created_repository() is True  # still the seed: removable
    backend = GitBackend.open(kb, initialize=True)
    backend.history.seed("seed")
    (kb / "later.md").write_text("x")
    backend.history.snapshot("later work")
    with pytest.raises(ConflictError, match="commits made after"):
        backend.history.discard_created_repository()
    assert (kb / ".git").exists() and len(_log(kb)) == 2


def test_rollback_refuses_a_symlinked_git_directory_and_never_reports_false_success(
    tmp_path: Path, clean_git_env: Path
) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    backend = GitBackend.open(kb, initialize=True)
    real = tmp_path / "elsewhere.git"
    (kb / ".git").rename(real)
    (kb / ".git").symlink_to(real)
    with pytest.raises(ConflictError, match="symlink"):
        backend.history.discard_created_repository()
    assert real.exists()
    (kb / ".git").unlink()
    assert backend.history.discard_created_repository() is False  # nothing there to remove


def test_a_failed_open_store_removes_the_repository_it_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage import facade as facade_mod

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(facade_mod, "DefaultAuthorizer", boom)
    root = tmp_path / "kb"
    with pytest.raises(RuntimeError, match="injected"):
        open_store(None, root, create=True)
    assert not (root / ".git").exists()
    assert not (root / "excluded" / ".git").exists()


def test_a_failed_open_store_keeps_a_repository_that_was_already_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage import facade as facade_mod

    root = tmp_path / "kb"
    root.mkdir()
    git(root, "init", "-q")
    (root / ".git" / "marker").write_text("keep")
    monkeypatch.setattr(
        facade_mod, "DefaultAuthorizer", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))
    )
    with pytest.raises(RuntimeError):
        open_store(None, root, create=True)
    assert (root / ".git" / "marker").read_text() == "keep"


def test_a_failed_backend_construction_after_a_seeded_create_leaves_no_repository(
    tmp_path: Path, clean_git_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _identity(tmp_path)
    kb = tmp_path / "kb"
    kb.mkdir()

    def boom(self: Any, *a: Any, **k: Any) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(GitBackend, "__init__", boom)
    with pytest.raises(RuntimeError, match="injected"):
        GitBackend.open(kb, initialize=True, seed_message="seed")
    assert not (kb / ".git").exists()


def test_the_files_backend_refuses_a_symlink_where_a_directory_is_named(tmp_path: Path) -> None:
    backend = FilesBackend(tmp_path)
    (tmp_path / "raw").mkdir()
    (tmp_path / "real").mkdir()
    (tmp_path / "raw" / "link").symlink_to(tmp_path / "real")
    with pytest.raises(ConflictError, match="symlink"):
        backend.remove_empty_dir(Key("raw", "link"))
    with pytest.raises(ConflictError, match="symlink"):
        backend.ensure_dir(Key("raw", "link"))
    assert (tmp_path / "real").is_dir()


@pytest.mark.parametrize("namespace", ["ledgers", "queue", "quarantine", "nope"])
def test_namespace_modes_refuses_namespaces_init_does_not_write(
    tmp_path: Path, namespace: str
) -> None:
    with pytest.raises(ValueError, match="may name only"):
        open_store(None, tmp_path / "kb", create=True, namespace_modes={namespace: 0o666})


@pytest.mark.parametrize("mode", [0o4755, 0o2755, 0o1777, 0o1000, -1, 0o7777, True, "0644"])
def test_namespace_modes_refuses_modes_outside_plain_permissions(tmp_path: Path, mode: Any) -> None:
    with pytest.raises(ValueError, match="0o000 and 0o777"):
        open_store(None, tmp_path / "kb", create=True, namespace_modes={"pages": mode})
    assert not (tmp_path / "kb").exists()


def test_a_sensitive_backend_stays_0600_whatever_the_layout_mode(tmp_path: Path) -> None:
    import dataclasses
    import os

    from athenaeum.storage.backends.files import KNOWLEDGE_ROOT_LAYOUT

    layout = {
        ns: dataclasses.replace(spec, mode=0o666) for ns, spec in KNOWLEDGE_ROOT_LAYOUT.items()
    }
    old = os.umask(0o022)
    try:
        FilesBackend(tmp_path, layout, sensitive=True).put(Key("raw", "s.txt"), b"x")
        FilesBackend(tmp_path, layout).put(Key("raw", "o.txt"), b"x")
    finally:
        os.umask(old)
    assert _mode(tmp_path / "raw" / "s.txt") == 0o600
    assert _mode(tmp_path / "raw" / "o.txt") == 0o644


def test_namespace_modes_do_not_reach_a_surface_location(tmp_path: Path) -> None:
    import os

    root = tmp_path / "kb"
    old = os.umask(0o022)
    try:
        with acting_as(Caller.system("cli")):
            store = open_store(None, root, create=True, namespace_modes={"pages": 0o666})
            store.put(Ref("pages", "s.md", None, "excluded"), b"x")
    finally:
        os.umask(old)
    assert _mode(root / "excluded" / "s.md") == 0o600
