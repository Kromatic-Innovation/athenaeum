# SPDX-License-Identifier: Apache-2.0
"""The git backend (athenaeum#3235): every history and sync method against real
repositories in a temporary directory, the declared-history refusal, the
journal mapping, and the screening hold on every whole-tree operation."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from athenaeum.storage.backend import BackendKeyError, ConflictError, Key
from athenaeum.storage.backends import git as git_backend_module
from athenaeum.storage.backends.files import KNOWLEDGE_ROOT_LAYOUT, FilesBackend
from athenaeum.storage.backends.git import (
    GIT_MISSING_MESSAGE,
    JOURNAL,
    GitBackend,
    HistoryMismatchError,
    HistoryUnavailable,
    InitResult,
    PushFailureReason,
    WorkingTreeNotCleanError,
)
from athenaeum.storage.conformance import BackendConformanceTests, RequiredOnly
from tests.env_contract import require
from tests.storage.test_backend_conformance import FILES_VOCAB

ADA = Key("pages", "people/ada.md")
BOB = Key("pages", "people/bob.md")
HELD = Key("raw", "notes/held.txt")
HELD_REL = "raw/notes/held.txt"


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=check
    )
    return result.stdout.strip()


def init_repo(path: Path, *, bare: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main", *(["--bare"] if bare else []))
    if not bare:
        git(path, "config", "user.email", "t@example.com")
        git(path, "config", "user.name", "T")
        git(path, "config", "commit.gpgsign", "false")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init_repo(tmp_path / "kb")


@pytest.fixture
def backend(repo: Path) -> GitBackend:
    return GitBackend.open(repo)


# -- the conformance suite ----------------------------------------------------------


class _GitBase(BackendConformanceTests):
    vocab = FILES_VOCAB

    def make_backend(self):  # type: ignore[no-untyped-def]
        self._tmp = tempfile.TemporaryDirectory()
        return GitBackend.open(init_repo(Path(self._tmp.name) / "kb"))

    def teardown_method(self, method: object = None) -> None:
        self._tmp.cleanup()


class _Emulated:
    def make_backend(self):  # type: ignore[no-untyped-def]
        return RequiredOnly(super().make_backend())  # type: ignore[misc]


class TestGitPagesRaw(_GitBase):
    namespaces = ("pages", "raw")


class TestGitPagesRawEmulated(_Emulated, TestGitPagesRaw):
    pass


class TestGitQueueLedgers(_GitBase):
    namespaces = ("queue", "ledgers")


class TestGitQueueLedgersEmulated(_Emulated, TestGitQueueLedgers):
    pass


class TestGitStateConfig(_GitBase):
    namespaces = ("state", "config")


class TestGitQuarantineJournal(_GitBase):
    namespaces = ("quarantine", "journal")


def test_it_declares_history_and_whether_it_can_sync(tmp_path: Path) -> None:
    local = GitBackend.open(init_repo(tmp_path / "a"))
    assert local.capabilities.history is True
    assert local.capabilities.sync is False
    assert local.capabilities.append and local.capabilities.move

    other = init_repo(tmp_path / "b")
    git(other, "remote", "add", "origin", str(tmp_path / "elsewhere"))
    assert GitBackend.open(other).capabilities.sync is True


# -- open() checks the declaration against the repository ---------------------------


def test_open_refuses_declared_git_without_a_repository(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(HistoryMismatchError, match="no repository"):
        GitBackend.open(plain, history="git")


def test_open_refuses_declared_none_over_a_repository(repo: Path) -> None:
    with pytest.raises(HistoryMismatchError, match="declared 'none' but a repository exists"):
        GitBackend.open(repo, history="none")


def test_open_refuses_declared_none_without_a_repository(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(HistoryMismatchError, match="files backend"):
        GitBackend.open(plain, history="none")


def test_open_refuses_an_unknown_declaration(repo: Path) -> None:
    with pytest.raises(ValueError, match="history must be one of"):
        GitBackend.open(repo, history="svn")


def test_open_can_create_the_repository_when_asked(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    backend = GitBackend.open(fresh, history="git", initialize=True)
    assert (fresh / ".git").exists()
    assert backend.history.head() is None
    assert backend.history.initialize() == InitResult(created=False)  # already there


def test_initialize_recreates_a_repository_removed_after_open(tmp_path: Path) -> None:
    backend = GitBackend.open(init_repo(tmp_path / "kb"))
    subprocess.run(["rm", "-rf", str(tmp_path / "kb" / ".git")], check=True)
    assert backend.history.initialize() == InitResult(created=True)
    assert (tmp_path / "kb" / ".git").exists()


# -- seeded initialize (athenaeum#3470) ---------------------------------------------


@pytest.fixture
def clean_git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A git environment of its own: no identity, no inherited hooks.

    ``user.useConfigOnly`` makes "no identity" true on every platform. Without it git
    guesses one from the login name and host name where it can (macOS; a Linux host with
    a fully qualified name), and the tests about a missing identity pass or fail by the
    machine they run on.
    """
    home = tmp_path / "home"
    home.mkdir()
    gitconfig = home / "gitconfig"
    gitconfig.write_text("[user]\n\tuseConfigOnly = true\n")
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


def _kb(tmp_path: Path) -> Path:
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "seed.md").write_text("seed\n")
    return kb


def _history(kb: Path, *, keep_repo: bool = False) -> git_backend_module.GitHistory:
    """The history of *kb*; a backend needs a repository to open, so make one and drop it."""
    existed = (kb / ".git").exists()
    if not existed:
        git(kb, "init", "-q")
    history = GitBackend(kb, history="git").history
    assert history is not None
    if not existed and not keep_repo:
        shutil.rmtree(kb / ".git")
    return history


def _log(kb: Path) -> list[str]:
    return git(kb, "log", "--format=%s").splitlines()


def test_a_bare_initialize_only_creates_the_repository(
    tmp_path: Path, clean_git_env: Path
) -> None:
    kb = _kb(tmp_path)
    assert _history(kb).initialize() == InitResult(created=True, identity_fallback=False)
    assert (kb / ".git").exists()
    assert git(kb, "rev-parse", "--verify", "-q", "HEAD", check=False) == ""


def test_a_seed_message_commits_everything(tmp_path: Path, clean_git_env: Path) -> None:
    kb = _kb(tmp_path)
    git(kb, "config", "--global", "user.name", "T")
    git(kb, "config", "--global", "user.email", "t@example.invalid")
    result = _history(kb).initialize(seed_message="seed it")
    assert result == InitResult(created=True, identity_fallback=False)
    assert _log(kb) == ["seed it"]
    assert git(kb, "ls-files") == "seed.md"


def test_the_seed_commit_runs_with_hooks_off(tmp_path: Path, clean_git_env: Path) -> None:
    hooks = tmp_path / "refusing-hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    git(tmp_path, "config", "--global", "core.hooksPath", str(hooks))
    git(tmp_path, "config", "--global", "user.name", "T")
    git(tmp_path, "config", "--global", "user.email", "t@example.invalid")
    kb = _kb(tmp_path)
    # control: the hook really refuses a commit made with hooks on
    control = tmp_path / "control"
    control.mkdir()
    (control / "f").write_text("x")
    git(control, "init", "-q")
    git(control, "add", ".")
    refused = subprocess.run(
        ["git", "commit", "-m", "c"], cwd=str(control), capture_output=True, text=True
    )
    assert refused.returncode != 0
    _history(kb).initialize(seed_message="seed it")
    assert _log(kb) == ["seed it"]


def test_a_missing_identity_falls_back_to_a_repo_local_one(
    tmp_path: Path, clean_git_env: Path
) -> None:
    kb = _kb(tmp_path)
    result = _history(kb).initialize(seed_message="seed it")
    assert result == InitResult(created=True, identity_fallback=True)
    assert _log(kb) == ["seed it"]
    assert git(kb, "config", "--local", "user.name") == "Athenaeum"
    assert git(kb, "config", "--local", "user.email") == "athenaeum@localhost"


def test_a_configured_identity_is_not_overridden(tmp_path: Path, clean_git_env: Path) -> None:
    git(tmp_path, "config", "--global", "user.name", "T")
    git(tmp_path, "config", "--global", "user.email", "t@example.invalid")
    kb = _kb(tmp_path)
    _history(kb).initialize(seed_message="seed it")
    assert git(kb, "config", "--local", "user.name", check=False) == ""


def test_a_missing_git_raises_with_the_init_text_and_leaves_nothing(
    tmp_path: Path, clean_git_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import init as init_module

    kb = _kb(tmp_path)
    history = _history(kb)
    monkeypatch.setenv("PATH", str(tmp_path / "no-such-bin"))
    assert shutil.which("git") is None
    with pytest.raises(HistoryUnavailable) as raised:
        history.initialize(seed_message="seed it")
    assert raised.value.reason == GIT_MISSING_MESSAGE == init_module._GIT_MISSING_MESSAGE
    assert not (kb / ".git").exists()
    assert (kb / "seed.md").read_text() == "seed\n"


def test_a_failed_commit_removes_the_repository_it_created(
    tmp_path: Path, clean_git_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb = _kb(tmp_path)
    # an identity is configured, so the commit fails for another reason: signing
    # with a program that always fails (signing is off unless the operator opts in).
    monkeypatch.setenv("ATHENAEUM_GIT_HOOKS_AND_SIGNING", "1")
    git(tmp_path, "config", "--global", "user.name", "T")
    git(tmp_path, "config", "--global", "user.email", "t@example.invalid")
    git(tmp_path, "config", "--global", "commit.gpgsign", "true")
    git(tmp_path, "config", "--global", "gpg.program", "false")
    with pytest.raises(HistoryUnavailable) as raised:
        _history(kb).initialize(seed_message="seed it")
    assert "commit" in raised.value.reason
    assert not (kb / ".git").exists()
    assert (kb / "seed.md").read_text() == "seed\n"


def test_an_existing_repository_is_left_untouched(tmp_path: Path, clean_git_env: Path) -> None:
    kb = _kb(tmp_path)
    git(kb, "init", "-q")
    git(kb, "config", "user.name", "T")
    git(kb, "config", "user.email", "t@example.invalid")
    before = (kb / ".git" / "HEAD").read_text()
    assert _history(kb).initialize(seed_message="seed it") == InitResult(created=False)
    assert git(kb, "rev-parse", "--verify", "-q", "HEAD", check=False) == ""
    assert (kb / ".git" / "HEAD").read_text() == before


def test_a_failure_never_removes_a_pre_existing_repository(
    tmp_path: Path, clean_git_env: Path
) -> None:
    kb = _kb(tmp_path)
    git(kb, "init", "-q")
    marker = kb / ".git" / "marker"
    marker.write_text("keep")
    _history(kb).initialize(seed_message="seed it")
    assert marker.read_text() == "keep"


# -- the journal lives inside the git directory -------------------------------------


def test_journal_objects_live_in_the_git_directory_and_are_never_staged(
    backend: GitBackend, repo: Path
) -> None:
    entry = Key(JOURNAL, "runs/one.jsonl")
    backend.put(entry, b"{}\n")
    backend.append(Key(JOURNAL, "runs/one.jsonl"), b"{}\n")
    backend.put(ADA, b"page")

    assert backend.read(entry) == b"{}\n{}\n"
    assert [m.key for m in backend.list(JOURNAL).items] == [entry]
    assert (repo / ".git" / "athenaeum" / JOURNAL / "runs" / "one.jsonl").is_file()
    assert not (repo / "runs").exists()

    backend.history.snapshot("snap")
    assert git(repo, "status", "--porcelain") == ""
    assert "one.jsonl" not in git(repo, "ls-files")
    assert "one.jsonl" not in git(repo, "log", "--name-only", "--format=")


def test_a_journal_key_cannot_be_committed_or_listed_at_a_revision(backend: GitBackend) -> None:
    backend.put(Key(JOURNAL, "x"), b"1")
    with pytest.raises(BackendKeyError, match="journal"):
        backend.history.commit([Key(JOURNAL, "x")], "no")
    with pytest.raises(BackendKeyError, match="journal"):
        backend.history.read_at(Key(JOURNAL, "x"), "HEAD")


def test_the_journal_works_in_a_linked_worktree(tmp_path: Path) -> None:
    main = init_repo(tmp_path / "main")
    (main / "seed.txt").write_text("x")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "seed")
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", str(linked), "-b", "side")
    assert (linked / ".git").is_file()

    backend = GitBackend.open(linked, history="git")
    backend.put(Key(JOURNAL, "a"), b"1")
    assert backend.read(Key(JOURNAL, "a")) == b"1"
    assert git(linked, "status", "--porcelain") == ""


# -- history ----------------------------------------------------------------------------


def test_snapshot_commits_everything_and_is_none_when_clean(
    backend: GitBackend, repo: Path
) -> None:
    assert backend.history.snapshot("empty") is None
    backend.put(ADA, b"one")
    point = backend.history.snapshot("first")
    assert point is not None and point.label == "first"
    assert point.rev == backend.history.head() == git(repo, "rev-parse", "HEAD")
    assert git(repo, "log", "-1", "--format=%s") == "first"
    assert backend.history.snapshot("again") is None


def test_snapshot_never_stages_an_excluded_path(backend: GitBackend, repo: Path) -> None:
    backend.put(ADA, b"page")
    backend.put(HELD, b"held")
    point = backend.history.snapshot("snap", exclude={HELD_REL})
    assert point is not None
    assert git(repo, "ls-files") == "wiki/people/ada.md"
    assert (repo / HELD_REL).read_bytes() == b"held"
    assert git(repo, "status", "--porcelain", "-uall") == f"?? {HELD_REL}"
    # Nothing but the held path changed: no commit at all.
    assert backend.history.snapshot("second", exclude={HELD_REL}) is None
    # Released, it is committed on the next snapshot.
    assert backend.history.snapshot("third") is not None
    assert HELD_REL in git(repo, "ls-files")


def test_snapshot_takes_a_staged_excluded_path_back_out(backend: GitBackend, repo: Path) -> None:
    backend.put(ADA, b"page")
    backend.put(HELD, b"held")
    git(repo, "add", HELD_REL)
    backend.history.snapshot("snap", exclude={HELD_REL})
    assert git(repo, "ls-files") == "wiki/people/ada.md"


def test_commit_takes_exactly_the_named_keys(backend: GitBackend, repo: Path) -> None:
    backend.put(ADA, b"a")
    backend.put(BOB, b"b")
    git(repo, "add", "wiki/people/bob.md")
    rev = backend.history.commit([ADA], "only ada")
    assert rev == backend.history.head()
    assert git(repo, "show", "--name-only", "--format=", "HEAD") == "wiki/people/ada.md"
    assert backend.history.uncommitted([ADA, BOB]) == [BOB]


def test_commit_can_record_an_unchanged_key_when_allowed(backend: GitBackend) -> None:
    backend.put(ADA, b"a")
    first = backend.history.commit([ADA], "one")
    with pytest.raises(subprocess.CalledProcessError):
        backend.history.commit([ADA], "two")
    second = backend.history.commit([ADA], "two", allow_empty=True)
    assert second != first


def test_read_at_list_at_and_changed(backend: GitBackend) -> None:
    backend.put(ADA, b"v1")
    backend.put(Key("pages", "top.md"), b"t")
    backend.put(Key("queue", "_deferred_work.md"), b"q")
    first = backend.history.snapshot("one").rev  # type: ignore[union-attr]
    backend.put(ADA, b"v2")
    backend.delete(Key("pages", "top.md"))
    backend.put(BOB, b"b")
    second = backend.history.snapshot("two").rev  # type: ignore[union-attr]

    assert backend.history.read_at(ADA, first) == b"v1"
    assert backend.history.read_at(ADA, second) == b"v2"
    assert backend.history.read_at(BOB, first) is None
    with pytest.raises(subprocess.CalledProcessError):
        backend.history.read_at(ADA, "no-such-rev")

    assert backend.history.list_at("pages", "", first) == [
        Key("pages", "people/ada.md"),
        Key("pages", "top.md"),
    ]
    assert backend.history.list_at("pages", "people/", second) == [ADA, BOB]
    assert backend.history.list_at("queue", "", second) == [Key("queue", "_deferred_work.md")]

    assert backend.history.changed(first, second) == [
        ADA,
        BOB,
        Key("pages", "top.md"),
    ]
    assert backend.history.changed(first, second, exclude={"wiki/people/bob.md"}) == [
        ADA,
        Key("pages", "top.md"),
    ]


def test_changed_leaves_out_paths_no_namespace_owns(backend: GitBackend, repo: Path) -> None:
    backend.put(ADA, b"a")
    first = backend.history.snapshot("one").rev  # type: ignore[union-attr]
    (repo / "stray.txt").write_text("x")
    second = backend.history.snapshot("two").rev  # type: ignore[union-attr]
    assert backend.history.changed(first, second) == []


def test_restore_returns_the_tree_to_a_revision(backend: GitBackend, repo: Path) -> None:
    backend.put(ADA, b"v1")
    first = backend.history.snapshot("one").rev  # type: ignore[union-attr]
    backend.put(ADA, b"v2")
    backend.put(BOB, b"b")
    backend.history.snapshot("two")
    backend.put(Key("pages", "loose.md"), b"untracked")

    backend.history.restore(first)

    assert backend.read(ADA) == b"v1"
    assert backend.stat(BOB) is None
    assert backend.stat(Key("pages", "loose.md")) is None
    assert backend.history.head() == first


def test_restore_keeps_the_bytes_of_an_excluded_path(backend: GitBackend, repo: Path) -> None:
    backend.put(ADA, b"v1")
    backend.put(HELD, b"committed")
    first = backend.history.snapshot("one").rev  # type: ignore[union-attr]
    backend.put(ADA, b"v2")
    backend.put(HELD, b"local edit")
    backend.put(Key("raw", "notes/new-held.txt"), b"never committed")

    backend.history.restore(first, exclude={HELD_REL, "raw/notes/new-held.txt"})

    assert backend.read(ADA) == b"v1"
    assert backend.read(HELD) == b"local edit"
    assert backend.read(Key("raw", "notes/new-held.txt")) == b"never committed"


def test_content_id_is_the_blob_id_of_the_working_file(backend: GitBackend, repo: Path) -> None:
    backend.put(ADA, b"hello\n")
    assert backend.history.content_id(ADA) == git(repo, "hash-object", "wiki/people/ada.md")


def test_pin_keeps_a_blob_no_commit_holds_and_reads_it_back(
    backend: GitBackend, repo: Path
) -> None:
    pin_id = backend.history.pin(b"raised copy")
    assert backend.history.read_pinned(pin_id) == b"raised copy"
    assert git(repo, "rev-parse", f"refs/athenaeum/pins/{pin_id}") == pin_id
    git(repo, "gc", "-q", "--prune=now")
    assert backend.history.read_pinned(pin_id) == b"raised copy"
    assert backend.history.read_pinned("0" * 40) is None
    assert backend.history.read_pinned("not-a-blob") is None


def test_uncommitted_reports_modified_staged_and_untracked(backend: GitBackend, repo: Path) -> None:
    backend.put(ADA, b"a")
    backend.put(BOB, b"b")
    backend.history.snapshot("seed")
    assert backend.history.uncommitted([ADA, BOB]) == []
    backend.put(ADA, b"changed")
    carol = Key("pages", "people/carol.md")
    backend.put(carol, b"new")
    assert backend.history.uncommitted([ADA, BOB, carol]) == [ADA, carol]
    assert backend.history.uncommitted([Key("pages", "people/missing.md")]) == []


def test_uncommitted_fails_closed_without_a_repository_of_its_own(
    backend: GitBackend, repo: Path
) -> None:
    backend.put(ADA, b"a")
    backend.history.snapshot("seed")
    subprocess.run(["rm", "-rf", str(repo / ".git")], check=True)
    with pytest.raises(HistoryMismatchError, match="no repository of its own"):
        backend.history.uncommitted([ADA])


def test_uncommitted_never_asks_a_parent_repository(tmp_path: Path) -> None:
    parent = init_repo(tmp_path / "parent")
    (parent / "seed.txt").write_text("x")
    git(parent, "add", "-A")
    git(parent, "commit", "-q", "-m", "seed")
    nested = parent / "kb"
    nested.mkdir()
    backend = GitBackend.open(init_repo(nested))
    backend.put(ADA, b"a")
    backend.history.snapshot("seed")
    assert backend.history.uncommitted([ADA]) == []
    subprocess.run(["rm", "-rf", str(nested / ".git")], check=True)
    # The parent repository would call the (now untracked) page dirty or clean;
    # either answer would come from the wrong repository.
    with pytest.raises(HistoryMismatchError):
        backend.history.uncommitted([ADA])


def test_deletion_messages_name_the_commits_that_deleted_a_key(backend: GitBackend) -> None:
    backend.put(ADA, b"a")
    first = backend.history.snapshot("add").rev  # type: ignore[union-attr]
    backend.delete(ADA)
    backend.history.snapshot("retire ada: duplicate")
    backend.put(BOB, b"b")
    second = backend.history.snapshot("add bob").rev  # type: ignore[union-attr]
    assert backend.history.deletion_messages(ADA, first, second) == ["retire ada: duplicate"]
    assert backend.history.deletion_messages(BOB, first, second) == []


# -- sync: two clones through a bare remote ---------------------------------------


@pytest.fixture
def clones(tmp_path: Path) -> tuple[GitBackend, GitBackend, Path]:
    remote = init_repo(tmp_path / "remote.git", bare=True)
    one = init_repo(tmp_path / "one")
    git(one, "remote", "add", "origin", str(remote))
    seed = GitBackend.open(one)
    seed.put(ADA, b"shared\n")
    seed.history.snapshot("seed")
    assert seed.sync.push().ok
    git(tmp_path, "clone", "-q", str(remote), "two")
    two = tmp_path / "two"
    git(two, "config", "user.email", "t@example.com")
    git(two, "config", "user.name", "T")
    git(two, "config", "commit.gpgsign", "false")
    return GitBackend.open(one), GitBackend.open(two), remote


def test_remote_reports_the_url_or_none(tmp_path: Path, clones) -> None:  # type: ignore[no-untyped-def]
    one, two, remote = clones
    assert one.sync.remote() == str(remote)
    assert two.sync.remote() == str(remote)
    assert GitBackend.open(init_repo(tmp_path / "solo")).sync.remote() is None


def test_fetch_returns_the_remote_tip_without_touching_the_tree(clones) -> None:  # type: ignore[no-untyped-def]
    one, two, _ = clones
    two.put(BOB, b"from two\n")
    two.history.snapshot("two adds bob")
    assert two.sync.push().ok

    before = one.history.head()
    tip = one.sync.fetch()
    assert tip == two.history.head()
    assert one.history.head() == before
    assert one.stat(BOB) is None


def test_two_clones_fetch_integrate_and_push(clones) -> None:  # type: ignore[no-untyped-def]
    one, two, remote = clones
    # Both edit different pages from the same base.
    one.put(Key("pages", "people/one.md"), b"one\n")
    one.history.snapshot("one edits")
    two.put(Key("pages", "people/two.md"), b"two\n")
    two.history.snapshot("two edits")
    assert two.sync.push().ok

    # one's push is refused: the remote moved.
    refused = one.sync.push()
    assert not refused.ok and refused.reason is PushFailureReason.REJECTED_REMOTE_MOVED

    local = one.history.head()
    tip = one.sync.fetch()
    base = git(one.history._repo, "merge-base", local, tip)
    merged = one.sync.integrate(
        base,
        local,
        tip,
        {"wiki/people/two.md": b"two\n"},
        message="merge two",
    )
    assert merged == one.history.head()
    assert git(one.history._repo, "rev-list", "--parents", "-n1", merged).split()[1:] == [
        local,
        tip,
    ]
    assert one.read(Key("pages", "people/two.md")) == b"two\n"
    assert one.read(Key("pages", "people/one.md")) == b"one\n"

    assert one.sync.push().ok
    assert git(remote, "rev-parse", "main") == merged
    assert git(one.history._repo, "status", "--porcelain") == ""


def test_integrate_refuses_when_the_branch_moved_or_base_is_not_an_ancestor(clones) -> None:  # type: ignore[no-untyped-def]
    one, two, _ = clones
    two.put(BOB, b"b")
    two.history.snapshot("two")
    two.sync.push()
    one.put(Key("pages", "one.md"), b"1")
    stale = one.history.snapshot("one").rev  # type: ignore[union-attr]
    tip = one.sync.fetch()
    base = git(one.history._repo, "merge-base", stale, tip)

    one.put(Key("pages", "later.md"), b"2")
    one.history.snapshot("later")
    with pytest.raises(ConflictError, match="not "):
        one.sync.integrate(base, stale, tip, {})
    with pytest.raises(ConflictError, match="not an ancestor"):
        one.sync.integrate(tip, one.history.head(), tip, {})


def test_integrate_leaves_an_unchanged_excluded_path_alone(clones) -> None:  # type: ignore[no-untyped-def]
    one, two, _ = clones
    two.put(BOB, b"b")
    two.history.snapshot("two")
    two.sync.push()
    one.put(HELD, b"held v1")
    one.history.snapshot("one holds nothing back")
    local = one.history.head()
    tip = one.sync.fetch()
    base = git(one.history._repo, "merge-base", local, tip)

    # Naming the held path with the content the local tree already has is a no-op.
    merged = one.sync.integrate(
        base, local, tip, {"wiki/people/bob.md": b"b", HELD_REL: b"held v1"}, exclude={HELD_REL}
    )
    assert one.read(HELD) == b"held v1"
    assert git(one.history._repo, "show", f"{merged}:{HELD_REL}") == "held v1"


def _held_conflict(clones):  # type: ignore[no-untyped-def]
    """Both clones know raw/notes/held.txt v1; two pushed v2; one holds a local v1b."""
    one, two, _ = clones
    one.put(HELD, b"v1")
    one.history.snapshot("v1")
    assert one.sync.push().ok
    git(two.history._repo, "pull", "-q", "--ff-only")
    two.put(HELD, b"v2")
    two.history.snapshot("v2")
    assert two.sync.push().ok
    one.put(Key("pages", "one.md"), b"1")
    local = one.history.snapshot("local work").rev  # type: ignore[union-attr]
    one.put(HELD, b"v1b, held back")
    tip = one.sync.fetch()
    base = git(one.history._repo, "merge-base", local, tip)
    return one, local, tip, base


def test_integrate_refuses_changes_that_would_overwrite_a_held_path(clones) -> None:  # type: ignore[no-untyped-def]
    one, local, tip, base = _held_conflict(clones)
    with pytest.raises(ConflictError, match="held paths"):
        one.sync.integrate(base, local, tip, {HELD_REL: b"v2"}, exclude={HELD_REL})
    # Nothing moved, nothing was lost.
    assert one.history.head() == local
    assert one.read(HELD) == b"v1b, held back"


def test_push_refuses_a_merge_commit_that_carries_a_held_path(clones) -> None:  # type: ignore[no-untyped-def]
    one, local, tip, base = _held_conflict(clones)
    # A merge that keeps v1 and so reverts the other clone's v2.
    git(one.history._repo, "stash", "-q", "-u")
    git(one.history._repo, "merge", "-q", "-s", "ours", "-m", "revert v2", tip)
    result = one.sync.push(exclude={HELD_REL})
    assert not result.ok and result.reason is PushFailureReason.OTHER
    assert HELD_REL in result.detail


def test_push_refuses_a_merge_commit_that_adds_a_held_path(clones) -> None:  # type: ignore[no-untyped-def]
    one, two, _ = clones
    two.put(HELD, b"held on the remote")
    two.history.snapshot("two commits the path")
    assert two.sync.push().ok
    one.put(Key("pages", "one.md"), b"1")
    one.history.snapshot("one edits")
    tip = one.sync.fetch()
    git(one.history._repo, "merge", "-q", "--no-ff", "-m", "merge", tip)
    # Against its first parent the merge adds the path (-m checks each parent).
    result = one.sync.push(exclude={HELD_REL})
    assert not result.ok and result.reason is PushFailureReason.OTHER
    assert HELD_REL in result.detail


def test_push_ignores_a_commit_that_only_deletes_a_held_path(clones) -> None:  # type: ignore[no-untyped-def]
    one, _, remote = clones
    one.put(HELD, b"already on the remote")
    one.history.snapshot("adds the path")
    assert one.sync.push().ok
    git(one.history._repo, "rm", "-q", HELD_REL)
    git(one.history._repo, "commit", "-q", "-m", "retires the path")
    assert HELD_REL not in git(one.history._repo, "ls-tree", "-r", "--name-only", "HEAD")

    assert one.sync.push(exclude={HELD_REL}).ok
    assert git(remote, "rev-parse", "main") == one.history.head()


def test_push_refuses_a_held_path_added_then_deleted_in_later_unpushed_commits(clones) -> None:  # type: ignore[no-untyped-def]
    one, _, remote = clones
    one.put(HELD, b"leaks through the earlier blob")
    one.history.snapshot("adds the path")
    git(one.history._repo, "rm", "-q", HELD_REL)
    git(one.history._repo, "commit", "-q", "-m", "deletes it again")

    result = one.sync.push(exclude={HELD_REL})
    assert not result.ok and result.reason is PushFailureReason.OTHER
    assert HELD_REL in result.detail
    assert git(remote, "rev-parse", "main") != one.history.head()


def test_integrate_refuses_when_the_branch_moves_between_check_and_merge(
    clones, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    one, two, _ = clones
    two.put(BOB, b"b")
    two.history.snapshot("two")
    two.sync.push()
    one.put(Key("pages", "one.md"), b"1")
    local = one.history.snapshot("one").rev  # type: ignore[union-attr]
    tip = one.sync.fetch()
    base = git(one.history._repo, "merge-base", local, tip)
    repo = one.history._repo
    real = git_backend_module.is_ancestor

    def moves_the_branch(*args, **kwargs):  # type: ignore[no-untyped-def]
        git(repo, "commit", "-q", "--allow-empty", "-m", "raced")
        monkeypatch.setattr(git_backend_module, "is_ancestor", real)
        return real(*args, **kwargs)

    monkeypatch.setattr(git_backend_module, "is_ancestor", moves_the_branch)
    with pytest.raises(ConflictError, match="not "):
        one.sync.integrate(base, local, tip, {"wiki/people/bob.md": b"b"})
    assert git(repo, "log", "-1", "--format=%s") == "raced"


def test_push_refuses_commits_that_contain_a_held_path(clones) -> None:  # type: ignore[no-untyped-def]
    one, _, remote = clones
    one.put(HELD, b"held")
    one.history.snapshot("accidentally commits the held path")

    result = one.sync.push(exclude={HELD_REL})
    assert not result.ok and result.reason is PushFailureReason.OTHER
    assert HELD_REL in result.detail
    assert git(remote, "rev-parse", "main") != one.history.head()

    # Without the hold the same push goes through.
    assert one.sync.push().ok
    assert git(remote, "rev-parse", "main") == one.history.head()


def test_push_with_a_hold_pushes_when_no_unpushed_commit_touches_it(clones) -> None:  # type: ignore[no-untyped-def]
    one, _, remote = clones
    one.put(ADA, b"changed\n")
    one.put(HELD, b"held")
    one.history.snapshot("snap", exclude={HELD_REL})
    assert one.sync.push(exclude={HELD_REL}).ok
    assert git(remote, "rev-parse", "main") == one.history.head()
    assert HELD_REL not in git(remote, "ls-tree", "-r", "--name-only", "main")


def test_rewritten_since_detects_a_rewritten_remote(clones, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    one, two, remote = clones
    seen = one.sync.fetch()
    with pytest.raises(HistoryMismatchError, match="fetch first"):
        two.sync.rewritten_since(seen)

    assert one.sync.rewritten_since(None) is False
    assert one.sync.rewritten_since(seen) is False

    # The remote's history is rewritten away from `seen`.
    other = init_repo(tmp_path / "rewrite")
    (other / "x.txt").write_text("x")
    git(other, "add", "-A")
    git(other, "commit", "-q", "-m", "unrelated root")
    git(other, "push", "-q", "--force", str(remote), "main:main")

    one.sync.fetch()
    assert one.sync.rewritten_since(seen) is True


def test_a_detached_head_with_no_named_branch_is_refused(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "kb")
    (repo / "a.txt").write_text("a")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a")
    git(repo, "checkout", "-q", "--detach")
    backend = GitBackend.open(repo)
    with pytest.raises(HistoryMismatchError, match="no branch"):
        backend.sync.fetch()
    named = GitBackend.open(repo, branch="main")
    assert named.sync._branch_name() == "main"


# -- it is still a files backend --------------------------------------------------------


def test_the_file_operations_are_the_files_backends(repo: Path) -> None:
    git_backend = GitBackend.open(repo)
    plain = FilesBackend(repo, KNOWLEDGE_ROOT_LAYOUT)
    git_backend.put(ADA, b"x")
    assert plain.read(ADA) == b"x"
    assert [m.key for m in git_backend.list("pages").items] == [
        m.key for m in plain.list("pages").items
    ]
    with pytest.raises(BackendKeyError):
        plain.list(JOURNAL)  # only the git backend has the journal namespace


def test_keys_and_repository_paths_round_trip_through_every_mount(backend: GitBackend) -> None:
    keys = [
        ADA,
        Key("queue", "_deferred_work.md"),
        Key("ledgers", "_verdicts/a.jsonl"),
        Key("config", "wiki/_schema/person.yaml"),
        Key("config", "athenaeum.yaml"),
        Key("raw", "notes/x.txt"),
    ]
    for key in keys:
        assert backend.key_for(backend.history._rel(key)) == key
    assert backend.history._rel(Key("config", "wiki/_schema/person.yaml")) == (
        "wiki/_schema/person.yaml"
    )
    assert backend.key_for("stray.txt") is None


def test_integrate_goes_ahead_while_an_excluded_file_is_uncommitted(clones) -> None:  # type: ignore[no-untyped-def]
    one, two, _ = clones
    two.put(BOB, b"b")
    two.history.snapshot("two")
    two.sync.push()
    one.put(Key("pages", "one.md"), b"1")
    local = one.history.snapshot("one").rev  # type: ignore[union-attr]
    one.put(HELD, b"held, never committed")
    tip = one.sync.fetch()
    base = git(one.history._repo, "merge-base", local, tip)

    with pytest.raises(WorkingTreeNotCleanError):
        one.sync.integrate(base, local, tip, {"wiki/people/bob.md": b"b"})
    merged = one.sync.integrate(
        base, local, tip, {"wiki/people/bob.md": b"b"}, exclude={HELD_REL}
    )
    assert merged == one.history.head()
    assert one.read(HELD) == b"held, never committed"
    assert HELD_REL not in git(one.history._repo, "ls-tree", "-r", "--name-only", merged)


def test_list_at_takes_a_string_prefix_not_only_a_directory(backend: GitBackend) -> None:
    backend.put(ADA, b"a")
    backend.put(Key("pages", "people/adam.md"), b"a")
    backend.put(BOB, b"b")
    rev = backend.history.snapshot("s").rev  # type: ignore[union-attr]
    assert [k.name for k in backend.history.list_at("pages", "people/ad", rev)] == [
        "people/ada.md",
        "people/adam.md",
    ]


def test_restore_keeps_what_a_registered_raw_hold_keeps_out_of_commits(
    backend: GitBackend, repo: Path
) -> None:
    from athenaeum.storage.backends import git as git_module

    backend.put(ADA, b"v1")
    first = backend.history.snapshot("one").rev  # type: ignore[union-attr]
    git_module.set_raw_hold(repo, lambda _repo, changed: [p for p in changed if p == HELD_REL])
    try:
        backend.put(ADA, b"v2")
        backend.put(HELD, b"screened, uncommitted")
        backend.history.snapshot("two")
        assert HELD_REL not in git(repo, "ls-files")

        backend.history.restore(first)  # no explicit exclude

        assert backend.read(ADA) == b"v1"
        assert backend.read(HELD) == b"screened, uncommitted"
        assert not (repo / ".git" / "athenaeum" / "restore-stash").exists() or not any(
            (repo / ".git" / "athenaeum" / "restore-stash").iterdir()
        )
    finally:
        git_module.set_raw_hold(repo, None)


def test_a_failed_restore_leaves_the_held_bytes_in_the_git_directory(
    backend: GitBackend, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.put(ADA, b"v1")
    first = backend.history.snapshot("one").rev  # type: ignore[union-attr]
    backend.put(HELD, b"only copy")

    def boom(*_a, **_k):  # type: ignore[no-untyped-def]
        raise RuntimeError("crash mid-restore")

    monkeypatch.setattr(git_backend_module, "restore_repo", boom)
    with pytest.raises(RuntimeError):
        backend.history.restore(first, exclude={HELD_REL})
    copies = list((repo / ".git" / "athenaeum" / "restore-stash").rglob("held.txt"))
    assert [c.read_bytes() for c in copies] == [b"only copy"]


# -- the raw hold is registered for a place, not for a spelling (athenaeum#3505) ----------


def _hold_only_held(_repo: Path, changed: list[str]) -> list[str]:
    return [p for p in changed if p == HELD_REL]


@pytest.mark.parametrize("alias_kind", ["symlink", "case"])
def test_a_raw_hold_applies_to_every_spelling_of_its_repository(
    repo: Path, tmp_path: Path, alias_kind: str
) -> None:
    """A registry looked up by the path's text missed a case-aliased repository path, and a
    snapshot taken through it committed the held raw files."""
    from athenaeum.storage.backends import git as git_module

    if alias_kind == "case":
        require("case_folding_volume")
        alias = repo.with_name(repo.name.upper())
    else:
        alias = tmp_path / "alias"
        alias.symlink_to(repo, target_is_directory=True)
    git_module.set_raw_hold(repo, _hold_only_held)
    try:
        assert git_module.has_raw_hold(alias)
        backend = GitBackend.open(alias)
        backend.put(ADA, b"v1")
        backend.put(HELD, b"screened, uncommitted")
        backend.history.snapshot("one")  # type: ignore[union-attr]
        assert "wiki/people/ada.md" in git(repo, "ls-files")
        assert HELD_REL not in git(repo, "ls-files")
        assert git_module.held_raw_paths_for_commit(alias, [HELD_REL, "raw/other"]) == [HELD_REL]
        with pytest.raises(ValueError, match="raw hold"):
            GitBackend.open(alias, initialize=True, seed_message="seed")
        git_module.set_raw_hold(alias, None)  # cleared through the alias too
        assert not git_module.has_raw_hold(repo)
    finally:
        git_module.set_raw_hold(repo, None)


def test_a_raw_hold_does_not_apply_to_another_repository(repo: Path, tmp_path: Path) -> None:
    from athenaeum.storage.backends import git as git_module

    other = init_repo(tmp_path / "kb2")
    git_module.set_raw_hold(repo, _hold_only_held)
    try:
        assert not git_module.has_raw_hold(other)
        assert not git_module.has_raw_hold(tmp_path / "missing")
        assert git_module.held_raw_paths_for_commit(other, [HELD_REL]) == []
    finally:
        git_module.set_raw_hold(repo, None)


def test_a_hold_lookup_that_fails_stops_the_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Out of descriptors is not "no hold registered": the held files would be committed.
    A registered root that may not be traversed is simply not this repository."""
    import errno

    from athenaeum.storage.backends import git as git_module

    git_module.set_raw_hold(repo, _hold_only_held)
    try:

        def exhausted(*_: object) -> bool:
            raise OSError(errno.EMFILE, "Too many open files")

        def forbidden(*_: object) -> bool:
            raise PermissionError(errno.EACCES, "Permission denied")

        monkeypatch.setattr(git_module.paths, "is_within_path", exhausted)
        with pytest.raises(OSError, match="Too many open files"):
            git_module.held_raw_paths_for_commit(repo, [HELD_REL])
        monkeypatch.setattr(git_module.paths, "is_within_path", forbidden)
        assert git_module.held_raw_paths_for_commit(repo, [HELD_REL]) == []
    finally:
        monkeypatch.undo()
        git_module.set_raw_hold(repo, None)


def test_sync_access_exposes_pull_and_upstream_push(tmp_path: Path) -> None:
    from athenaeum.request_context import Caller, acting_as
    from athenaeum.storage import DEFAULT_ADAPTER_NAME, PullResult
    from athenaeum.storage.authz import AccessDenied
    from athenaeum.storage.facade import open_store
    from tests.storage.facade_support import RecordingAuthorizer

    remote = init_repo(tmp_path / "remote.git", bare=True)
    one = init_repo(tmp_path / "one")
    git(one, "remote", "add", "origin", str(remote))
    (one / "wiki").mkdir()
    (one / "wiki" / "ada.md").write_text("shared\n")
    git(one, "add", "-A")
    git(one, "commit", "-q", "-m", "seed")
    git(one, "push", "-q", "-u", "origin", "main")
    git(tmp_path, "clone", "-q", str(remote), "two")
    two = tmp_path / "two"
    git(two, "config", "user.email", "t@example.com")
    git(two, "config", "user.name", "T")
    git(two, "checkout", "-q", "-b", "work", "--track", "origin/main")
    git(two, "config", "push.default", "upstream")

    authz = RecordingAuthorizer()
    store = open_store(
        {"storage": {"history": "git"}}, two, cache_dir=tmp_path / "cache", authorizer=authz
    )
    sync = store.sync(DEFAULT_ADAPTER_NAME)
    (one / "wiki" / "bob.md").write_text("from one\n")
    git(one, "add", "-A")
    git(one, "commit", "-q", "-m", "one adds bob")
    git(one, "push", "-q", "origin", "main")
    with acting_as(Caller.system("cli")):
        pulled = sync.pull()
        assert isinstance(pulled, PullResult) and pulled.ok and pulled.returncode == 0
        assert (two / "wiki" / "bob.md").exists()
        (two / "wiki" / "cy.md").write_text("from two\n")
        git(two, "add", "-A")
        git(two, "commit", "-q", "-m", "two adds cy")
        pushed = sync.push(upstream=True)
        assert pushed.ok and pushed.returncode == 0
        assert git(remote, "rev-parse", "refs/heads/main") == git(two, "rev-parse", "HEAD")
        assert git(remote, "branch", "--list", "work") == ""
        assert sync.push(branch="work").ok  # ``branch=`` passes through; no upstream: own name
        assert git(remote, "rev-parse", "refs/heads/work") == git(two, "rev-parse", "HEAD")
    assert [op for _, op, _ in authz.asked] == ["sync.fetch", "sync.push", "sync.push"]
    denied = open_store(
        {"storage": {"history": "git"}},
        one,
        cache_dir=tmp_path / "cache-denied",
        authorizer=RecordingAuthorizer(deny_all=True),
    )
    with pytest.raises(AccessDenied):
        denied.sync(DEFAULT_ADAPTER_NAME).pull()


def test_sync_access_pull_refuses_a_non_fast_forward(tmp_path: Path) -> None:
    from athenaeum.request_context import Caller, acting_as
    from athenaeum.storage import DEFAULT_ADAPTER_NAME
    from athenaeum.storage.facade import open_store

    remote = init_repo(tmp_path / "remote.git", bare=True)
    one = init_repo(tmp_path / "one")
    git(one, "remote", "add", "origin", str(remote))
    (one / "wiki").mkdir()
    (one / "wiki" / "ada.md").write_text("shared\n")
    git(one, "add", "-A")
    git(one, "commit", "-q", "-m", "seed")
    git(one, "push", "-q", "-u", "origin", "main")
    git(tmp_path, "clone", "-q", str(remote), "two")
    two = tmp_path / "two"
    git(two, "config", "user.email", "t@example.com")
    git(two, "config", "user.name", "T")
    # With this setting a pull that is not told ``--ff-only`` rewrites the local commit.
    git(two, "config", "pull.rebase", "true")
    (one / "wiki" / "bob.md").write_text("from one\n")
    git(one, "add", "-A")
    git(one, "commit", "-q", "-m", "one adds bob")
    git(one, "push", "-q", "origin", "main")
    (two / "wiki" / "cy.md").write_text("from two\n")
    git(two, "add", "-A")
    git(two, "commit", "-q", "-m", "two adds cy")
    local = git(two, "rev-parse", "HEAD")

    store = open_store({"storage": {"history": "git"}}, two, cache_dir=tmp_path / "cache")
    with acting_as(Caller.system("cli")):
        result = store.sync(DEFAULT_ADAPTER_NAME).pull()
    assert not result.ok and result.returncode != 0 and result.detail
    assert git(two, "rev-parse", "HEAD") == local
    assert not (two / "wiki" / "bob.md").exists()
