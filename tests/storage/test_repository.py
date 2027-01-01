# SPDX-License-Identifier: Apache-2.0
"""``storage.repository(path)`` (athenaeum#3519): a repository named by path, with
history, pull and upstream push, against real repositories with a bare remote."""

from __future__ import annotations

import multiprocessing
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage.backends import git as git_module
from athenaeum.storage.backends import gitexec
from athenaeum.storage.backends.git import GitBackend, Repository
from athenaeum.storage.backends.gitexec import GitCommandError
from athenaeum.storage.filestore import FilesystemStore
from tests.storage.facade_support import RecordingAuthorizer, _store_locations  # noqa: F401
from tests.storage.test_git_backend import git, init_repo


def write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def commit_all(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = init_repo(tmp_path / "kb")
    write(root / "wiki" / "ada.md", "ada\n")
    commit_all(root, "seed")
    return root


@pytest.fixture
def repo(root: Path) -> Repository:
    found = storage.repository(root)
    assert found is not None
    return found


def clone(remote: Path, target: Path) -> Path:
    git(target.parent, "clone", "-q", str(remote), target.name)
    git(target, "config", "user.email", "t@example.com")
    git(target, "config", "user.name", "T")
    git(target, "config", "commit.gpgsign", "false")
    return target


@pytest.fixture
def pair(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Two clones (``one``, ``two``) of a bare remote that holds one commit on ``main``."""
    remote = init_repo(tmp_path / "remote.git", bare=True)
    one = init_repo(tmp_path / "one")
    git(one, "remote", "add", "origin", str(remote))
    write(one / "wiki" / "ada.md", "shared\n")
    commit_all(one, "seed")
    git(one, "push", "-q", "-u", "origin", "main")
    return one, clone(remote, tmp_path / "two"), remote


def opened(path: Path, **kw: Any) -> Repository:
    found = storage.repository(path, **kw)
    assert found is not None
    return found


# -- finding the repository --------------------------------------------------------------


def test_finds_the_containing_repository_from_a_nested_surface(root: Path) -> None:
    nested = root / "surfaces" / "team" / "wiki"
    nested.mkdir(parents=True)
    found = storage.repository(nested)
    assert found is not None and found.root.samefile(root)
    assert storage.repository_root(nested / "not-yet" / "page.md").samefile(root)  # type: ignore[union-attr]
    assert storage.has_repository(root) and not storage.has_repository(nested)
    assert found.head() == git(root, "rev-parse", "HEAD")


def test_returns_none_outside_any_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert storage.repository(plain) is None and storage.repository_root(plain) is None

    def no_git(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(git_module, "run_git", no_git)
    assert storage.repository(plain) is None


def test_a_path_outside_the_repository_is_refused(repo: Repository, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        repo.content_id(tmp_path / "elsewhere.md")
    with pytest.raises(ValueError):
        repo.is_ignored("../elsewhere.md")
    assert repo.content_id(repo.root / "wiki" / "ada.md") == repo.content_id("wiki/ada.md")


# -- scoped commits -------------------------------------------------------------------------


def test_commit_paths_returns_none_when_nothing_changed(repo: Repository, root: Path) -> None:
    head = repo.head()
    assert repo.commit_paths(["wiki/ada.md"], "nothing") is None
    assert repo.head() == head
    kept = repo.commit_paths(["wiki/ada.md"], "kept as published", allow_empty=True)
    assert kept is not None and kept == repo.head() != head


def test_commit_paths_commits_only_the_named_paths(repo: Repository, root: Path) -> None:
    write(root / "wiki" / "ada.md", "ada v2\n")
    write(root / "wiki" / "bob.md", "bob\n")
    git(root, "add", "wiki/bob.md")  # staged by something else: must not ride along
    rev = repo.commit_paths([root / "wiki" / "ada.md"], "only ada")
    assert rev == git(root, "rev-parse", "HEAD")
    assert git(root, "show", "--name-only", "--format=", "HEAD") == "wiki/ada.md"
    assert repo.uncommitted(["wiki/ada.md", "wiki/bob.md"]) == ["wiki/bob.md"]
    assert not repo.is_clean()


def test_remove_paths_refuses_a_modified_file_and_deletes_nothing(
    repo: Repository, root: Path
) -> None:
    write(root / "wiki" / "bob.md", "bob\n")
    commit_all(root, "bob")
    head = repo.head()
    write(root / "wiki" / "bob.md", "bob, edited and not committed\n")
    with pytest.raises(storage.HistoryError):
        repo.remove_paths(["wiki/ada.md", "wiki/bob.md"], "retire both")
    assert (root / "wiki" / "ada.md").exists() and (root / "wiki" / "bob.md").exists()
    assert repo.head() == head
    assert git(root, "diff", "--cached", "--name-only") == ""

    git(root, "checkout", "--", "wiki/bob.md")
    rev = repo.remove_paths(["wiki/ada.md", "wiki/bob.md"], "retire both")
    assert rev == repo.head() != head
    assert not (root / "wiki" / "ada.md").exists() and not (root / "wiki" / "bob.md").exists()
    assert repo.tracked_paths("wiki") == []


# -- reads ----------------------------------------------------------------------------------


def test_changed_paths_includes_paths_no_namespace_owns(root: Path) -> None:
    base = git(root, "rev-parse", "HEAD")
    write(root / ".gitignore", "*.tmp\n")
    write(root / "wiki" / "bob.md", "bob\n")
    tip = commit_all(root, "ignore and bob")
    assert opened(root).changed_paths(base, tip) == [".gitignore", "wiki/bob.md"]
    # The counter-example: the keyed history of the same pair drops the path no namespace owns.
    keys = GitBackend.open(root).history.changed(base, tip)
    assert [str(key) for key in keys] == ["pages:bob.md"]


def _outcome(read: Any) -> Any:
    try:
        return read()
    except storage.HistoryError:
        return "failed"


def test_read_paths_at_gives_what_read_path_at_gives(repo: Repository, root: Path) -> None:
    payloads = {
        "wiki/empty.md": b"",
        "wiki/bytes.bin": b"\xff\x00\r\n",
        "wiki/no-newline.md": b"a\n\nb",
        "wiki/new\nline.md": b"1\n",
        "wiki/return.md\r": b"2\n",
        "wiki/ two  blanks .md ": b"3\n",
        "wiki/[a]*?.md": b"4\n",
        " leading.md": b"5\n",
        "\ttab.md": b"5\n",
        ":colon.md": b"6\n",
        "wiki/bad.fail": b"7\n",
        "wiki/after.md": b"8\n",
        "wiki/large.md": b"0123456789\n" * 30_000,
        "wiki/changed.up": b"9\n",
    }
    for rel, data in payloads.items():
        write(root / rel, data)
    (root / "wiki" / "link.up").symlink_to("target")
    # The last three name no file here, but what is left of three names git would cut short.
    cut = "/wiki/return.md filter=up\n/leading.md filter=up\n/tab.md filter=up\n"
    write(root / ".gitattributes", "*.up filter=up\n*.fail filter=broken\n" + cut)
    rev = commit_all(root, "mixed")
    git(root, "config", "filter.up.smudge", "cat; echo added by the filter")
    git(root, "config", "filter.broken.smudge", "false")
    git(root, "config", "filter.broken.required", "true")
    asked = [*sorted(payloads), "wiki/link.up", "wiki", "wiki/absent.md", "wiki/after.md"]
    for at in (rev, "HEAD", "no-such-revision"):
        together = [
            (path, "failed" if isinstance(data, storage.HistoryError) else data)
            for path, data in repo.read_paths_at(asked, at)
        ]
        assert together == [
            (path, _outcome(lambda path=path: repo.read_path_at(path, at)))  # type: ignore[misc]
            for path in asked
        ]
        found = dict(together)
        if at != "no-such-revision":
            assert found["wiki/link.up"] == b"target" and found["wiki/bad.fail"] == "failed"
            assert found["wiki/changed.up"] == b"9\nadded by the filter\n"
            assert found["wiki/after.md"] == b"8\n" and found["wiki/absent.md"] is None
            for name in ("wiki/return.md\r", " leading.md", "\ttab.md"):
                assert found[name] == payloads[name]
    with pytest.raises(ValueError):
        repo.read_paths_at(["wiki/ada.md", "../elsewhere.md"], "HEAD")


def test_read_paths_at_reads_every_file_from_one_commit(repo: Repository, root: Path) -> None:
    names = ["raw/a.md", "raw/b.md", "raw/own\nread.md"]  # the last one has its own git
    for name in names:
        write(root / name, "old\n")
    commit_all(root, "old")
    reading = repo.read_paths_at(names, "HEAD")
    assert next(reading) == (names[0], b"old\n")
    for name in names:
        write(root / name, "new\n")
    commit_all(root, "new")
    assert list(reading) == [(name, b"old\n") for name in names[1:]]


def test_read_paths_at_never_asks_git_for_a_submodule(
    repo: Repository, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = git(root, "rev-parse", "HEAD")
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{head},raw/module")
    git(root, "commit", "-q", "-m", "a submodule")
    assert repo.read_path_at("raw/module", "HEAD") is None
    monkeypatch.setattr(
        gitexec.ObjectReader, "read", lambda *a: pytest.fail("the listing says what it is")
    )
    assert list(repo.read_paths_at(["raw/module"], "HEAD")) == [("raw/module", None)]


def test_read_paths_at_reads_the_rest_when_an_object_or_a_folder_is_damaged(
    repo: Repository, root: Path
) -> None:
    for name in ("a", "b", "c"):
        write(root / "raw" / f"{name}.md", f"{name}\n")
    write(root / "other" / "x.md", "x\n")
    commit_all(root, "seed")

    def drop(spec: str) -> None:
        oid = git(root, "rev-parse", spec)
        (root / ".git" / "objects" / oid[:2] / oid[2:]).unlink()

    drop("HEAD:raw/b.md")
    asked = ["raw/a.md", "raw/b.md", "raw/c.md"]

    def check() -> None:
        first, second, third = (data for _, data in repo.read_paths_at(asked, "HEAD"))
        assert (first, third) == (b"a\n", b"c\n") and isinstance(second, storage.HistoryError)

    check()
    drop("HEAD:other")  # now the listing of the whole tree fails
    check()


def test_read_path_at_missing_revision_is_none_and_bytes_are_raw(
    repo: Repository, root: Path
) -> None:
    payload = b"\xff\xfe not utf-8 \x00\r\n"
    write(root / "wiki" / "blob.bin", payload)
    rev = commit_all(root, "bytes")
    assert repo.read_path_at("wiki/blob.bin", rev) == payload
    assert repo.read_path_at("wiki/absent.md", rev) is None
    assert repo.read_path_at("wiki/blob.bin", "0" * 40) is None
    assert repo.read_path_at("wiki/blob.bin", "no-such-revision") is None
    with pytest.raises(storage.HistoryError):
        repo.read_path_at("wiki/blob.bin", "no-such-revision", missing_ok=False)
    blob = repo.content_id_at("wiki/blob.bin", rev)
    assert blob == repo.content_id("wiki/blob.bin") == repo.content_id_of(payload)
    assert repo.read_blob(blob, "wiki/blob.bin") == payload  # type: ignore[arg-type]
    assert repo.list_paths_at(rev, "wiki") == ["wiki/ada.md", "wiki/blob.bin"]


def test_is_ignored(repo: Repository, root: Path) -> None:
    write(root / ".gitignore", "*.tmp\ncache/\n")
    assert repo.is_ignored("scratch.tmp") and repo.is_ignored(root / "cache" / "x.json")
    assert not repo.is_ignored("wiki/ada.md")


def test_first_commit(repo: Repository, root: Path) -> None:
    first = git(root, "rev-parse", "HEAD")
    write(root / "wiki" / "ada.md", "ada v2\n")
    commit_all(root, "edit ada")
    assert repo.first_commit("wiki/ada.md") == first
    assert repo.first_commit("wiki/never.md") is None


def test_addition_order_follows_the_history_and_leaves_out_what_is_not_in_it(
    repo: Repository, root: Path
) -> None:
    write(root / "d" / "a.json", "a\n")
    write(root / "d" / "b.json", "b\n")
    commit_all(root, "a and b together")
    write(root / "d" / "c.json", "c\n")
    commit_all(root, "c later")
    write(root / "d" / "a.json", "a edited\n")  # an edit is not an addition
    commit_all(root, "edit a")
    write(root / "d" / "untracked.json", "u\n")
    order = repo.addition_order("d")
    assert order["a.json"] == order["b.json"] < order["c.json"]
    assert "untracked.json" not in order
    assert repo.addition_order("elsewhere") == {}


def test_log_follows_a_rename(repo: Repository, root: Path) -> None:
    first = git(root, "rev-parse", "HEAD")
    git(root, "mv", "wiki/ada.md", "wiki/lovelace.md")
    renamed = commit_all(root, "rename")
    write(root / "wiki" / "lovelace.md", "ada\nmore\n")
    edited = commit_all(root, "edit")
    assert repo.log("wiki/lovelace.md") == [
        (edited, "wiki/lovelace.md"),
        (renamed, "wiki/lovelace.md"),
        (first, "wiki/ada.md"),
    ]
    assert repo.log("wiki/lovelace.md", follow=False) == [
        (edited, "wiki/lovelace.md"),
        (renamed, "wiki/lovelace.md"),
    ]
    odd = 'wiki/a b\t\u00e9 "q".md'  # a name git would quote in line output
    git(root, "mv", "wiki/lovelace.md", odd)
    moved = commit_all(root, "odd name")
    assert repo.log(odd)[:2] == [(moved, odd), (edited, "wiki/lovelace.md")]
    assert repo.tracked_paths("wiki") == [odd]
    fresh = "wiki/new\tname.md"
    write(root / fresh, "new\n")
    commit_all(root, "a new odd name")
    assert repo.added_paths("wiki/new*.md") == [fresh]


def test_added_paths_searches_all_refs(repo: Repository, root: Path) -> None:
    git(root, "checkout", "-q", "-b", "side")
    write(root / "raw" / "retros" / "2026-01-02--12-34.md", "retro\n")
    commit_all(root, "retro on a side branch")
    git(root, "checkout", "-q", "main")
    pattern = "raw/retros/2026-01-02--*.md"
    assert repo.added_paths(pattern) == ["raw/retros/2026-01-02--12-34.md"]
    assert repo.added_paths(pattern, all_refs=False) == []


def test_head_info(repo: Repository, root: Path, tmp_path: Path) -> None:
    info = repo.head_info()
    assert info is not None
    date, subject = info
    assert subject == "seed" and date == git(root, "log", "-1", "--format=%cI")
    empty = opened(init_repo(tmp_path / "empty"))
    assert empty.head() is None and empty.head_info() is None
    assert empty.current_branch() == "main"


def test_move_path_keeps_history(repo: Repository, root: Path) -> None:
    first = git(root, "rev-parse", "HEAD")
    repo.move_path("wiki/ada.md", "wiki/people/lovelace.md", "move ada")
    assert not (root / "wiki" / "ada.md").exists()
    assert (root / "wiki" / "people" / "lovelace.md").read_text() == "ada\n"
    assert repo.is_clean()
    assert [rev for rev, _ in repo.log("wiki/people/lovelace.md")] == [repo.head(), first]
    # Without a message the move is staged and left for the caller's own commit.
    repo.move_path("wiki/people/lovelace.md", "wiki/ada.md")
    assert git(root, "diff", "--cached", "--name-status", "-M") == (
        "R100\twiki/people/lovelace.md\twiki/ada.md"
    )


def test_revision_questions(repo: Repository, root: Path) -> None:
    base = repo.head()
    assert base is not None
    write(root / "wiki" / "bob.md", "bob\n")
    tip = commit_all(root, "bob")
    assert repo.is_ancestor(base, tip) and not repo.is_ancestor(tip, base)
    assert repo.merge_base(base, tip) == base
    assert repo.merges_between(base, tip) == []
    git(root, "rm", "-q", "wiki/bob.md")
    gone = commit_all(root, "retire bob: superseded")
    assert repo.deletion_messages("wiki/bob.md", tip, gone) == ["retire bob: superseded"]
    assert repo.tracked_paths() == ["wiki/ada.md"]


def test_snapshot_and_restore(repo: Repository, root: Path) -> None:
    base = repo.head()
    assert base is not None
    write(root / "wiki" / "bob.md", "bob\n")
    snap = repo.snapshot("with bob")
    assert snap == repo.head() != base and repo.snapshot("nothing") is None
    repo.restore(base)
    assert repo.head() == base and not (root / "wiki" / "bob.md").exists()


# -- pull -----------------------------------------------------------------------------------


def _three_line_page(one: Path, two: Path) -> None:
    """Give both clones a three-line ``ada.md``, so two edits can touch different lines."""
    write(one / "wiki" / "ada.md", "first\nmiddle\nlast\n")
    commit_all(one, "three lines")
    git(one, "push", "-q", "origin", "main")
    git(two, "pull", "-q", "origin", "main")


def test_pull_fast_forwards_with_autostash_and_reports_returncode(
    pair: tuple[Path, Path, Path],
) -> None:
    one, two, _ = pair
    _three_line_page(one, two)
    write(one / "wiki" / "ada.md", "first\nmiddle\nlast, from one\n")
    tip = commit_all(one, "one edits the last line")
    git(one, "push", "-q", "origin", "main")
    # The dirty file is the very file the pull updates: without a stash git refuses.
    write(two / "wiki" / "ada.md", "first, local and not committed\nmiddle\nlast\n")

    repo = opened(two)
    before = repo.head()
    refused = repo.pull(autostash=False)
    assert not refused.ok and refused.returncode != 0 and repo.head() == before

    result = repo.pull()  # no branch: the checkout's configured upstream
    assert isinstance(result, storage.PullResult)
    assert result.ok and result.returncode == 0
    assert repo.head() == tip
    assert (two / "wiki" / "ada.md").read_text() == (
        "first, local and not committed\nmiddle\nlast, from one\n"
    )
    assert git(two, "stash", "list") == ""

    again = repo.pull(branch="main")
    assert again.ok and again.returncode == 0 and repo.head() == tip


def test_pull_non_fast_forward_returns_not_ok_without_raising(
    pair: tuple[Path, Path, Path],
) -> None:
    one, two, _ = pair
    write(one / "wiki" / "bob.md", "from one\n")
    remote_tip = commit_all(one, "one adds bob")
    git(one, "push", "-q", "origin", "main")
    write(two / "wiki" / "cy.md", "from two\n")
    local = commit_all(two, "two adds cy")
    # With this setting a pull that is not told ``--ff-only`` rewrites the local commit.
    git(two, "config", "pull.rebase", "true")

    repo = opened(two)
    result = repo.pull()
    assert not result.ok and result.returncode != 0
    assert result.detail and len(result.detail) <= 2000
    assert repo.head() == local  # nothing merged, nothing rewritten
    assert not (two / "wiki" / "bob.md").exists()

    missing = opened(two, remote="nowhere").pull()
    assert not missing.ok and missing.returncode != 0 and repo.head() == local

    # The counter-example: asked not to insist on a fast-forward, git reconciles the
    # histories its own way (here a rebase, so the local commit is rewritten).
    rebased = repo.pull(ff_only=False)
    assert rebased.ok and rebased.returncode == 0
    assert repo.head() != local and git(two, "rev-parse", "HEAD~1") == remote_tip
    assert (two / "wiki" / "bob.md").exists() and (two / "wiki" / "cy.md").exists()


# -- push -----------------------------------------------------------------------------------


def test_push_upstream_follows_the_configured_upstream_branch(
    pair: tuple[Path, Path, Path],
) -> None:
    _, two, remote = pair
    git(two, "checkout", "-q", "-b", "work", "--track", "origin/main")
    git(two, "config", "push.default", "upstream")
    write(two / "wiki" / "cy.md", "from two\n")
    tip = commit_all(two, "two adds cy")

    repo = opened(two)
    result = repo.push(upstream=True)
    assert result.ok and result.reason is None and result.returncode == 0
    assert git(remote, "rev-parse", "refs/heads/main") == tip
    assert git(remote, "branch", "--list", "work") == ""

    # The counter-example: without ``upstream`` the branch is pushed under its own name.
    assert repo.push().ok
    assert git(remote, "rev-parse", "refs/heads/work") == tip

    # A named branch is pushed as ``git push origin work`` pushes it: to its upstream.
    write(two / "wiki" / "di.md", "from two\n")
    newer = commit_all(two, "two adds di")
    assert repo.push(upstream=True, branch="work").ok
    assert git(remote, "rev-parse", "refs/heads/main") == newer
    assert git(remote, "rev-parse", "refs/heads/work") == tip


def test_push_upstream_under_gits_default_is_a_bare_git_push(
    pair: tuple[Path, Path, Path],
) -> None:
    """``push(upstream=True)`` is ``git push <remote> [branch]`` and nothing more: under
    git's default ``push.default = simple`` it does exactly what that command does."""
    _, two, remote = pair
    main_before = git(remote, "rev-parse", "refs/heads/main")
    git(two, "checkout", "-q", "-b", "work", "--track", "origin/main")
    git(two, "config", "push.default", "simple")
    write(two / "wiki" / "cy.md", "from two\n")
    tip = commit_all(two, "two adds cy")

    repo = opened(two)
    # No branch: ``simple`` refuses a branch whose upstream has another name.
    refused = repo.push(upstream=True)
    assert not refused.ok and refused.returncode != 0
    assert refused.reason is storage.PushFailureReason.OTHER
    # A named branch: ``git push origin work`` updates the branch of the same name.
    assert repo.push(upstream=True, branch="work").ok
    assert git(remote, "rev-parse", "refs/heads/work") == tip
    assert git(remote, "rev-parse", "refs/heads/main") == main_before


def test_push_result_carries_returncode(pair: tuple[Path, Path, Path]) -> None:
    one, two, _ = pair
    write(one / "wiki" / "bob.md", "from one\n")
    commit_all(one, "one adds bob")
    git(one, "push", "-q", "origin", "main")
    write(two / "wiki" / "cy.md", "from two\n")
    commit_all(two, "two adds cy")

    repo = opened(two)
    for result in (repo.push(), repo.push(upstream=True)):
        assert not result.ok and result.returncode != 0
        assert result.reason is storage.PushFailureReason.REJECTED_REMOTE_MOVED
        assert result.detail and len(result.detail) <= 2000
    other = opened(two, remote="nowhere").push(upstream=True)
    assert not other.ok and other.returncode != 0
    assert other.reason is storage.PushFailureReason.OTHER
    assert storage.PushResult(ok=True).returncode == 0


def test_push_never_forces(pair: tuple[Path, Path, Path]) -> None:
    one, two, remote = pair
    write(one / "wiki" / "bob.md", "from one\n")
    remote_tip = commit_all(one, "one adds bob")
    git(one, "push", "-q", "origin", "main")
    write(two / "wiki" / "cy.md", "from two\n")
    commit_all(two, "two adds cy")
    git(two, "config", "push.default", "upstream")

    repo = opened(two)
    assert not repo.push().ok and not repo.push(upstream=True).ok
    assert not repo.push(upstream=True, branch="main").ok
    for forcing in ("+main", "+refs/heads/main:refs/heads/main", "--force", "main:main"):
        with pytest.raises(ValueError):
            repo.push(upstream=True, branch=forcing)
        with pytest.raises(ValueError):
            repo.push(branch=forcing)
    with pytest.raises(ValueError):
        storage.repository(two, remote="--force")
    assert git(remote, "rev-parse", "refs/heads/main") == remote_tip


def test_pull_and_push_follow_the_stores_git_policy(pair: tuple[Path, Path, Path]) -> None:
    """Operator ruling 2026-11-30: no hook exception. Pull and push run under the one
    storage git policy (hooks and signing off unless the store opts in)."""
    one, two, remote = pair
    hooks = two / ".git" / "hooks"
    marker = two / ".git" / "hook-ran"
    for name in ("pre-push", "post-merge"):
        hook = write(hooks / name, f"#!/bin/sh\necho {name} >> '{marker}'\nexit 0\n")
        hook.chmod(0o755)
    # A local setting, so an operator's global ``core.hooksPath`` cannot hide these hooks.
    git(two, "config", "core.hooksPath", str(hooks))
    repo = opened(two)

    def round_trip(label: str) -> None:
        write(one / "wiki" / f"{label}.md", "from one\n")
        commit_all(one, f"one adds {label}")
        git(one, "push", "-q", "origin", "main")
        assert repo.pull().ok
        write(two / "wiki" / f"{label}-two.md", "from two\n")
        commit_all(two, f"two adds {label}")
        assert repo.push(upstream=True).ok
        git(one, "pull", "-q", "origin", "main")

    round_trip("default")
    assert not marker.exists()  # the default: the repository's hooks do not run

    gitexec.set_repo_hooks_and_signing(two, True)
    try:
        round_trip("opted-in")
    finally:
        gitexec.set_repo_hooks_and_signing(two, None)
    assert marker.read_text().split() == ["post-merge", "pre-push"]


def test_fetch_fast_forward_and_rewritten_since(pair: tuple[Path, Path, Path]) -> None:
    one, two, remote = pair
    write(one / "wiki" / "bob.md", "from one\n")
    tip = commit_all(one, "one adds bob")
    git(one, "push", "-q", "origin", "main")

    repo = opened(two)
    seen = repo.head()
    assert repo.remote_url() == str(remote) and repo.remote_url("nowhere") is None
    assert repo.fetch() == tip and repo.head() == seen
    assert not repo.rewritten_since(seen)
    repo.fast_forward(tip)
    assert repo.head() == tip and (two / "wiki" / "bob.md").exists()
    with pytest.raises(storage.HistoryError):
        repo.fast_forward(seen)  # type: ignore[arg-type]  # not a descendant: never rewinds


def test_integrate_writes_one_merge_commit(pair: tuple[Path, Path, Path]) -> None:
    one, two, _ = pair
    write(one / "wiki" / "bob.md", "from one\n")
    commit_all(one, "one adds bob")
    git(one, "push", "-q", "origin", "main")
    write(two / "wiki" / "cy.md", "from two\n")
    local = commit_all(two, "two adds cy")

    repo = opened(two)
    remote_tip = repo.fetch()
    base = repo.merge_base(local, remote_tip)
    assert base is not None
    merged = repo.integrate(base, local, remote_tip, {"wiki/bob.md": b"from one\n"})
    assert repo.head() == merged and repo.merges_between(base, merged) == [merged]
    assert repo.push().ok


# -- the raw hold ---------------------------------------------------------------------------


def test_held_raw_path_is_not_committed_and_blocks_remove(repo: Repository, root: Path) -> None:
    # ``tracked.txt`` is committed and clean, so git itself would remove or move it:
    # only the hold stops that. ``held.txt`` was never committed.
    write(root / "raw" / "tracked.txt", "committed before it was screened\n")
    commit_all(root, "a raw file")
    write(root / "raw" / "held.txt", "not screened yet\n")
    write(root / "raw" / "free.txt", "screened\n")
    held = {"raw/held.txt", "raw/tracked.txt"}
    storage.set_raw_hold(root, lambda _repo, named: [p for p in named if p in held])
    try:
        assert storage.has_raw_hold(root)
        assert repo.commit_paths(["raw/held.txt"], "only held") is None
        rev = repo.commit_paths(["raw/held.txt", "raw/free.txt"], "both named")
        assert rev is not None
        assert git(root, "show", "--name-only", "--format=", "HEAD") == "raw/free.txt"
        write(root / "wiki" / "bob.md", "bob\n")
        assert repo.snapshot("whole tree") is not None
        assert "raw/held.txt" not in repo.tracked_paths()

        head = repo.head()
        assert repo.uncommitted(["raw/tracked.txt"]) == []
        for refused in (
            lambda: repo.remove_paths(["raw/tracked.txt"], "remove"),
            lambda: repo.remove_paths(["raw/free.txt", "raw/tracked.txt"], "remove"),
            lambda: repo.remove_paths(["raw/free.txt", "raw/held.txt"], "remove"),
            lambda: repo.move_path("raw/tracked.txt", "raw/moved.txt", "move"),
            lambda: repo.move_path("raw/tracked.txt", "raw/moved.txt"),
        ):
            with pytest.raises(storage.HistoryError, match="held"):
                refused()
        assert (root / "raw" / "tracked.txt").read_text() == "committed before it was screened\n"
        assert (root / "raw" / "free.txt").exists() and (root / "raw" / "held.txt").exists()
        assert not (root / "raw" / "moved.txt").exists()
        assert "raw/tracked.txt" in repo.tracked_paths("raw")
        assert repo.head() == head and git(root, "diff", "--cached", "--name-only") == ""

        base = git(root, "rev-parse", "HEAD~1")
        repo.restore(base)
        assert (root / "raw" / "held.txt").read_text() == "not screened yet\n"
        assert not (root / "wiki" / "bob.md").exists()
    finally:
        storage.set_raw_hold(root, None)


def test_push_refuses_unpushed_commits_that_carry_a_held_path(
    pair: tuple[Path, Path, Path],
) -> None:
    _, two, remote = pair
    before = git(remote, "rev-parse", "refs/heads/main")
    write(two / "raw" / "held.txt", "committed before the hold\n")
    commit_all(two, "raw")
    write(two / "raw" / "held.txt", "changed, so the hold names it\n")
    storage.set_raw_hold(two, lambda _repo, changed: [p for p in changed if p == "raw/held.txt"])
    try:
        repo = opened(two)
        for result in (repo.push(), repo.push(upstream=True)):
            assert not result.ok and "held" in result.detail
        assert git(remote, "rev-parse", "refs/heads/main") == before
    finally:
        storage.set_raw_hold(two, None)


# -- authorization --------------------------------------------------------------------------


def test_calls_ask_the_owning_facade_authorizer(tmp_path: Path) -> None:
    loc = storage.DEFAULT_ADAPTER_NAME
    authorizer = RecordingAuthorizer(deny={("history.commit", loc)})
    store = storage.open_facade(
        {"storage": {"history": "git"}},
        tmp_path / "knowledge",
        create=True,
        cache_dir=tmp_path / "cache",
        authorizer=authorizer,
    )
    root = tmp_path / "knowledge"
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "T")
    repo = storage.repository(root / "wiki")
    assert repo is not None and repo.root.samefile(root)
    assert store.repository(loc).root == repo.root  # type: ignore[union-attr]
    assert store.has_history(loc) and not store.has_history("no-such-location")
    write(root / "wiki" / "ada.md", "ada\n")
    with acting_as(Caller.system("cli")):
        head = repo.head()
        assert ("history.read", loc) in [(op, loc) for _, op, loc in authorizer.asked]
        for refused in (
            lambda: repo.commit_paths(["wiki/ada.md"], "denied"),
            lambda: repo.snapshot("denied"),
            lambda: repo.remove_paths(["wiki/ada.md"], "denied"),
            lambda: repo.pin(b"denied"),
        ):
            with pytest.raises(storage.AccessDenied):
                refused()
        assert repo.head() == head and (root / "wiki" / "ada.md").exists()
        asked = [(op, loc) for _, op, loc in authorizer.asked]
        assert ("history.commit", loc) in asked
        assert repo.remote_url() is None
        repo.push()
        asked = [(op, loc) for _, op, loc in authorizer.asked]
        assert ("sync.fetch", loc) in asked and ("sync.push", loc) in asked
    assert all(caller.system_name == "cli" for caller, _, _ in authorizer.asked[-2:])


def test_a_repository_no_facade_owns_asks_nobody(tmp_path: Path, repo: Repository) -> None:
    authorizer = RecordingAuthorizer(deny_all=True)
    storage.open_facade(
        {"storage": {"history": "none"}},
        tmp_path / "other-knowledge",
        create=True,
        cache_dir=tmp_path / "cache",
        authorizer=authorizer,
    )
    assert repo.head() is not None and repo.commit_paths(["wiki/ada.md"], "x") is None
    assert authorizer.asked == []


def test_pin_refuses_a_ref_outside_refs_athenaeum(repo: Repository, root: Path) -> None:
    for ref in ("refs/heads/main", "HEAD", "refs/athenaeum/../heads/main", "refs/athenaeum/"):
        with pytest.raises(ValueError):
            repo.pin(b"payload", ref=ref)
    assert git(root, "rev-parse", "HEAD") == repo.head()
    blob = repo.pin(b"payload", ref="refs/athenaeum/accepted/one")
    assert git(root, "rev-parse", "refs/athenaeum/accepted/one") == blob
    assert repo.read_blob(blob) == b"payload"
    default = repo.pin(b"other")
    assert git(root, "rev-parse", f"refs/athenaeum/pins/{default}") == default


# -- hardening (review of athenaeum#3528) -----------------------------------------------------


def _deny_all_store(knowledge: Path, cache: Path) -> RecordingAuthorizer:
    authorizer = RecordingAuthorizer(deny_all=True)
    storage.open_facade(
        {"storage": {"history": "none"}},
        knowledge,
        create=True,
        cache_dir=cache,
        authorizer=authorizer,
    )
    return authorizer


def _audit_rows(cache: Path) -> list[dict[str, Any]]:
    return list(storage.local.ledger("access_audit", cache_dir=cache).read())


def _refusal(call: Any) -> tuple[str, str, str | None]:
    with pytest.raises(storage.AccessDenied) as refused:
        call()
    return refused.value.op, refused.value.location, refused.value.reason


def test_a_call_with_no_caller_is_refused_as_the_facade_refuses_it(tmp_path: Path) -> None:
    """The repository gate shares the facade's caller rule exactly (athenaeum#3225): with
    no ambient caller both refuse (:class:`NoCallerError`), before any authorizer is asked
    and before any audit row is written."""
    from athenaeum.request_context import current_caller

    cache = tmp_path / "cache"
    authorizer = RecordingAuthorizer()
    store = storage.open_facade(
        {"storage": {"history": "git"}},
        tmp_path / "knowledge",
        create=True,
        cache_dir=cache,
        authorizer=authorizer,
    )
    home = storage.DEFAULT_ADAPTER_NAME
    excluded = next(name for name in store.locations() if name != home)
    repo = storage.repository(tmp_path / "knowledge")
    assert repo is not None
    # ``acting_as(None)``: the test suite itself runs every test as a named caller.
    with acting_as(None):
        assert current_caller() is None
        for call in (
            lambda: store.history(home).snapshot("nothing to commit"),
            lambda: store.history(excluded).head(),
            lambda: repo.snapshot("nothing to commit"),
            repo.head,
        ):
            with pytest.raises(storage.NoCallerError):
                call()
    assert authorizer.asked == []
    assert not [row for row in _audit_rows(cache) if row["op"].startswith("history.")]


def test_a_call_with_no_caller_is_refused_and_changes_nothing(tmp_path: Path) -> None:
    """A deny-all store and no caller: refused before the authorizer; nothing is restored,
    nothing is committed."""
    top = init_repo(tmp_path / "knowledge")
    write(top / "wiki" / "secret.md", "kept\n")
    commit_all(top, "one")
    write(top / "wiki" / "secret.md", "kept, second version\n")
    head = commit_all(top, "two")
    authorizer = RecordingAuthorizer(deny_all=True)
    store = storage.open_facade(
        {"storage": {"history": "git"}}, top, cache_dir=tmp_path / "cache", authorizer=authorizer
    )
    home = storage.DEFAULT_ADAPTER_NAME
    with acting_as(None):
        with pytest.raises(storage.NoCallerError):
            store.history(home).restore("HEAD~1")
        for build in (lambda: storage.Repository(top / "wiki"), lambda: storage.repository(top)):
            handle = build()
            assert handle is not None
            for call in (
                lambda: handle.restore("HEAD~1"),
                handle.head,
                lambda: handle.snapshot("x"),
                handle.pull,
                handle.push,
            ):
                with pytest.raises(storage.NoCallerError):
                    call()
    assert authorizer.asked == []
    assert (top / "wiki" / "secret.md").read_text() == "kept, second version\n"
    assert git(top, "rev-parse", "HEAD") == head


def test_a_named_caller_the_authorizer_denies_is_refused(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    store = storage.open_facade(
        {"storage": {"history": "git"}}, tmp_path / "knowledge", create=True, cache_dir=cache
    )
    excluded = next(name for name in store.locations() if name != storage.DEFAULT_ADAPTER_NAME)
    repo = storage.repository(tmp_path / "knowledge")
    assert repo is not None
    # A server process outside any request is named, and is not the install's owner.
    with acting_as(Caller.system("serve")), pytest.raises(storage.AccessDenied) as refusal:
        repo.head()
    assert (refusal.value.op, refusal.value.location) == ("history.read", excluded)
    inner = Path(store._locations[excluded].root)
    with acting_as(Caller(principal="someone", transport="test")):
        with pytest.raises(storage.AccessDenied):
            repo.read_path_at(inner / "a.md", "HEAD")
        with pytest.raises(storage.AccessDenied):
            repo.tracked_paths()
        # A read that names a path is judged where that path is (athenaeum#3513): the
        # home location grants this caller, as it does for the same read on the facade.
        write(tmp_path / "knowledge" / "wiki" / "a.md", "a\n")
        assert repo.read_path_at("wiki/a.md", "HEAD") is None
    with acting_as(Caller.system("cli")):  # the owner is granted
        assert repo.head() is None


def test_a_repository_call_with_no_caller_is_refused(tmp_path: Path) -> None:
    storage.open_facade(
        {"storage": {"history": "git"}},
        tmp_path / "knowledge",
        create=True,
        cache_dir=tmp_path / "cache",
    )
    repo = storage.repository(tmp_path / "knowledge")
    assert repo is not None
    for refused in (repo.head, lambda: repo.snapshot("x"), repo.pull, repo.push):
        with acting_as(None), pytest.raises(storage.NoCallerError):
            refused()
    with acting_as(Caller.system("cli")):
        assert repo.head() is None
    # Nothing ran without a caller, so nothing is recorded as unattributed.
    rows = _audit_rows(tmp_path / "cache")
    assert not [row for row in rows if row["principal"].endswith("unattributed")]


@pytest.mark.parametrize("geometry", ["at", "inside", "above"])
def test_a_handle_is_gated_on_the_repository_top_level(tmp_path: Path, geometry: str) -> None:
    """A store location at, inside or above the repository's top level is asked, however
    the handle was built and whichever directory of the repository it was built from."""
    top = init_repo(tmp_path / "outer" / "top")
    write(top / "kb" / "wiki" / "secret.md", "kept\n")
    write(top / "other" / "x.md", "x\n")
    commit_all(top, "one")
    write(top / "kb" / "wiki" / "secret.md", "kept, second version\n")
    head = commit_all(top, "two")
    knowledge = {"at": top, "inside": top / "kb", "above": tmp_path / "outer"}[geometry]
    authorizer = _deny_all_store(knowledge, tmp_path / "cache")
    held = authorizer  # keep the facade's authorizer (and so the test's intent) in view
    assert held.asked == []

    builders = (
        lambda: storage.Repository(top / "other"),
        lambda: storage.Repository(top),
        lambda: storage.repository(top / "other" / "x.md"),
    )
    for build in builders:
        handle = build()
        assert handle is not None and handle.root.samefile(top)
        for refused in (
            lambda: handle.restore("HEAD~1"),
            lambda: handle.snapshot("x"),
            lambda: handle.pull(),
            lambda: handle.push(),
            lambda: handle.integrate("a", "b", "c", {}),
            lambda: handle.fast_forward("HEAD"),
            lambda: handle.head(),
        ):
            asked = len(authorizer.asked)
            with acting_as(Caller.system("cli")), pytest.raises(storage.AccessDenied):
                refused()
            assert len(authorizer.asked) > asked
    assert (top / "kb" / "wiki" / "secret.md").read_text() == "kept, second version\n"
    assert git(top, "rev-parse", "HEAD") == head


def test_a_location_root_that_cannot_be_resolved_is_still_asked_about(
    tmp_path: Path, repo: Repository
) -> None:
    """A location whose root the kernel cannot resolve is not provably somewhere else,
    so its store is asked rather than skipped."""
    import shutil

    knowledge = tmp_path / "elsewhere"
    authorizer = _deny_all_store(knowledge, tmp_path / "cache")
    assert repo.head() is not None and authorizer.asked == []  # unrelated: not asked
    shutil.rmtree(knowledge)
    knowledge.symlink_to(knowledge)  # a link to itself: resolving it never ends
    try:
        # Refused either by the authorizer or, for a sensitive location, because the
        # audit row cannot be placed either; what matters is that it was asked.
        with pytest.raises((storage.AccessDenied, storage.local.LocalRefusal)):
            repo.head()
        assert [op for _, op, _ in authorizer.asked][:1] == ["history.read"]
    finally:
        # The store may outlive this test; give it back a root that resolves, so it
        # is unrelated to every other test's repository again.
        knowledge.unlink()
        knowledge.mkdir()


def test_a_handle_cannot_be_built_outside_a_repository(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ValueError):
        storage.Repository(plain)


#: Every public call of a handle and the operation it asks the authorizer about.
_OPERATIONS: dict[str, list[tuple[str, tuple[Any, ...]]]] = {
    "history.read": [
        ("head", ()),
        ("head_info", ()),
        ("current_branch", ()),
        ("is_clean", ()),
        ("uncommitted", ([],)),
        ("status", ([],)),
        ("tracked_paths", ()),
        ("is_ignored", ("x",)),
        ("is_ancestor", ("a", "b")),
        ("merge_base", ("a", "b")),
        ("merges_between", ("a", "b")),
        ("commits_touching", ("a", "b", "x")),
        ("changed_paths", ("a", "b")),
        ("list_paths_at", ("HEAD",)),
        ("read_path_at", ("x", "HEAD")),
        ("read_paths_at", (["x"], "HEAD")),
        ("content_id", ("x",)),
        ("content_id_at", ("x", "HEAD")),
        ("content_id_of", (b"",)),
        ("read_blob", ("0" * 40,)),
        ("first_commit", ("x",)),
        ("log", ("x",)),
        ("added_paths", ("x",)),
        ("committed_files", ("x",)),
        ("committed_folders", ("x",)),
        ("committed_link_targets", ()),
        ("ignored_by", (["x"],)),
        ("addition_order", ("x",)),
        ("is_shallow", ()),
        ("deletion_messages", ("x", "a", "b")),
    ],
    "history.commit": [
        ("snapshot", ("label",)),
        ("commit_paths", (["x"], "message")),
        ("remove_paths", (["x"], "message")),
        ("move_path", ("x", "y")),
        ("restore", ("HEAD",)),
        ("pin", (b"",)),
    ],
    "sync.fetch": [
        ("remote_url", ()),
        ("fetch", ()),
        ("rewritten_since", (None,)),
        ("pull", ()),
        ("pin_checkout_bytes", ("x",)),
    ],
    "sync.push": [
        ("push", ()),
        ("integrate", ("a", "b", "c", {})),
        ("fast_forward", ("a",)),
    ],
}


def test_each_call_asks_about_its_own_operation(tmp_path: Path) -> None:
    loc = storage.DEFAULT_ADAPTER_NAME
    authorizer = RecordingAuthorizer()
    storage.open_facade(
        {"storage": {"history": "git"}},
        tmp_path / "knowledge",
        create=True,
        cache_dir=tmp_path / "cache",
        authorizer=authorizer,
    )
    repo = storage.repository(tmp_path / "knowledge")
    assert repo is not None
    listed = {name for calls in _OPERATIONS.values() for name, _ in calls}
    public = {name for name in vars(Repository) if not name.startswith("_")}
    # ``root`` is a read-only attribute and the lease is not a data call.
    assert public - listed == {"root", "lease", "release_lease"}

    with acting_as(Caller.system("cli")):
        for op, calls in _OPERATIONS.items():
            # Only this operation is denied: a call that asked about another one, or
            # about none, would go through to git instead of being refused.
            authorizer.deny = {(op, loc)}
            for name, args in calls:
                authorizer.asked.clear()
                with pytest.raises(storage.AccessDenied) as refusal:
                    getattr(repo, name)(*args)
                assert refusal.value.op == op, name
                # Every location in the repository is asked, and about this operation only.
                asked = [(asked_op, where) for _, asked_op, where in authorizer.asked]
                assert (op, loc) in asked and {asked_op for asked_op, _ in asked} == {op}, name
    assert repo.head() is None  # nothing was committed along the way


def test_a_path_through_a_symlink_that_leaves_the_repository_is_refused(
    repo: Repository, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    write(outside / "outside.txt", "not in the repository\n")
    (root / "lnk").symlink_to(Path("..") / "outside")
    head = commit_all(root, "a link that leaves the repository")
    for refused in (
        lambda: repo.move_path("wiki/ada.md", "lnk/newdir/y.md"),
        lambda: repo.move_path(root / "wiki" / "ada.md", root / "lnk" / "newdir" / "y.md"),
        lambda: repo.move_path("lnk/outside.txt", "wiki/taken.md"),
        lambda: repo.content_id("lnk/outside.txt"),
        lambda: repo.content_id(root / "lnk" / "outside.txt"),
        lambda: repo.read_path_at("lnk/outside.txt", "HEAD"),
        lambda: repo.is_ignored("lnk/outside.txt"),
        lambda: repo.commit_paths(["lnk/outside.txt"], "x"),
        lambda: repo.remove_paths(["lnk/outside.txt"], "x"),
        lambda: repo.uncommitted(["lnk/newdir/y.md"]),
    ):
        with pytest.raises(ValueError):
            refused()
    assert sorted(p.name for p in outside.iterdir()) == ["outside.txt"]
    assert (outside / "outside.txt").read_text() == "not in the repository\n"
    assert (root / "wiki" / "ada.md").exists() and not (root / "wiki" / "taken.md").exists()
    assert repo.is_clean() and repo.head() == head


def test_path_arguments_are_never_patterns(repo: Repository, root: Path) -> None:
    write(root / "wiki" / "bob.md", "bob\n")
    head = commit_all(root, "bob")
    for pattern in (":(top)*.md", ":(glob)**/*.md", "wiki/*.md", "wiki/*"):
        with pytest.raises(storage.HistoryError):
            repo.remove_paths([pattern], "a pattern, not a path")
        assert repo.first_commit(pattern) is None and repo.log(pattern) == []
        assert repo.deletion_messages(pattern, "HEAD~1", "HEAD") == []
    assert repo.tracked_paths("wiki/*") == [] and repo.tracked_paths("wiki") == [
        "wiki/ada.md",
        "wiki/bob.md",
    ]
    write(root / "wiki" / "bob.md", "bob, edited\n")
    assert repo.commit_paths(["wiki/*.md"], "a pattern") is None
    assert repo.uncommitted(["wiki/bob.md"]) == ["wiki/bob.md"]
    assert (root / "wiki" / "ada.md").exists() and repo.head() == head
    assert git(root, "diff", "--cached", "--name-only") == ""
    # A file really named like a pattern is still reachable, and only that file.
    write(root / "wiki" / "*.md", "odd\n")
    assert repo.commit_paths(["wiki/*.md"], "the odd file") is not None
    assert git(root, "show", "--name-only", "--format=", "HEAD") == "wiki/*.md"
    repo.remove_paths(["wiki/*.md"], "remove the odd file")
    assert (root / "wiki" / "ada.md").exists() and (root / "wiki" / "bob.md").exists()


def _failing_on(verb: str, monkeypatch: pytest.MonkeyPatch) -> None:
    real = git_module.run_git

    def run(where: Any, *args: str, **kwargs: Any) -> Any:
        if verb in args:
            raise GitCommandError(1, ["git", verb], b"", b"refused", argv=["git", verb])
        return real(where, *args, **kwargs)

    monkeypatch.setattr(git_module, "run_git", run)


def test_remove_paths_puts_the_files_back_when_the_commit_fails(
    repo: Repository, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(root / "wiki" / "bob.md", "bob\n")
    head = commit_all(root, "bob")
    with monkeypatch.context() as patched:
        _failing_on("commit", patched)
        with pytest.raises(storage.HistoryError):
            repo.remove_paths(["wiki/ada.md", "wiki/bob.md"], "retire both")
    assert (root / "wiki" / "ada.md").read_text() == "ada\n"
    assert (root / "wiki" / "bob.md").read_text() == "bob\n"
    assert repo.is_clean() and repo.head() == head


def test_a_refused_move_leaves_nothing_behind(
    repo: Repository, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = repo.head()
    write(root / "wiki" / "new.md", "not tracked\n")

    def nothing_changed() -> None:
        assert git(root, "status", "--porcelain") == "?? wiki/new.md"
        assert not (root / "wiki" / "deep").exists()
        assert (root / "wiki" / "ada.md").read_text() == "ada\n" and repo.head() == head

    ran: list[str] = []
    real = git_module.run_git
    with monkeypatch.context() as patched:
        patched.setattr(
            git_module, "run_git", lambda where, *a, **k: ran.extend(a) or real(where, *a, **k)
        )
        with pytest.raises(storage.HistoryError, match="exists"):  # never overwritten
            repo.move_path("wiki/new.md", "wiki/ada.md")
    # Refused by the check, before anything was staged or handed to ``git mv``.
    assert "add" not in ran and "mv" not in ran
    nothing_changed()
    with pytest.raises(storage.HistoryError):  # no such source
        repo.move_path("wiki/absent.md", "wiki/deep/dir/y.md")
    nothing_changed()
    for verb in ("mv", "commit"):  # git itself refuses, after the source was staged
        with monkeypatch.context() as patched:
            _failing_on(verb, patched)
            with pytest.raises(storage.HistoryError):
                repo.move_path("wiki/new.md", "wiki/deep/dir/y.md", "move")
        nothing_changed()
    repo.move_path("wiki/new.md", "wiki/deep/dir/y.md", "move")
    assert (root / "wiki" / "deep" / "dir" / "y.md").read_text() == "not tracked\n"
    assert repo.is_clean()


# -- the repository lease -------------------------------------------------------------------


def _hold_lease(path: str, ready: Any, done: Any) -> None:
    held = storage.repository(path)
    assert held is not None and held.lease()[0] == storage.LEASE_TAKEN
    ready.set()
    done.wait(30)
    held.release_lease()


def test_repository_lease_outcomes(
    repo: Repository, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert repo.lease() == (storage.LEASE_TAKEN, "")
    assert repo.lease() == (storage.LEASE_TAKEN, "")  # a second ask by this process re-enters
    repo.release_lease()

    context = multiprocessing.get_context("spawn")
    ready, done = context.Event(), context.Event()
    holder = context.Process(target=_hold_lease, args=(str(root), ready, done))
    holder.start()
    try:
        assert ready.wait(30)
        assert repo.lease()[0] == storage.LEASE_HELD
    finally:
        done.set()
        holder.join(30)
    assert repo.lease()[0] == storage.LEASE_TAKEN
    repo.release_lease()

    def no_git_dir(_repo: Path) -> Path:
        raise GitCommandError(128, ["git", "rev-parse"], b"", b"", argv=["git"])

    import athenaeum.storage.sync_lease as sync_lease

    monkeypatch.setattr(sync_lease, "git_dir", no_git_dir)
    assert repo.lease()[0] == storage.LEASE_NOT_TAKEN


# -- FilesystemStore.uncommitted_paths over real working trees ---------------------
# (moved from tests/test_store_uncommitted_paths.py, athenaeum#3225)
#
# Issue athenaeum#1944 added this method as the fail-CLOSED precondition behind
# ``athenaeum subject-population --from-report --apply``: a target page with
# uncommitted local changes must be refused, never silently merged into. The
# regression these tests pin: parsing the newline ``git status --porcelain``
# format, which under the default ``core.quotePath=true`` C-quotes any path with
# non-ASCII bytes or shell-special characters, so a dirty page read CLEAN and the
# guard failed OPEN. The plain-ASCII case is asserted beside the exotic ones.

_SURFACE = "wiki"


def _git_in(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True)


@pytest.fixture
def uncommitted_repo(tmp_path: Path) -> Path:
    """A real git working tree with one committed page per exotic name."""
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    _git_in(root, "init", "-q", "-b", "trunk")
    _git_in(root, "config", "user.email", "test@example.invalid")
    _git_in(root, "config", "user.name", "Test")
    # core.quotePath is left at its default on purpose -- that default is
    # exactly the condition the parsing regression depended on.
    for name in _ALL_NAMES:
        (root / "wiki" / name).write_text("committed\n", encoding="utf-8")
    _git_in(root, "add", "-A")
    _git_in(root, "commit", "-q", "-m", "seed")
    return root


_ASCII = "plain.md"
_NON_ASCII = "café-résumé.md"
_SPACED = "two words.md"
_TRAILING_SPACE = "trailing .md"
_ALL_NAMES = (_ASCII, _NON_ASCII, _SPACED, _TRAILING_SPACE)


def _store(root: Path) -> FilesystemStore:
    return FilesystemStore(root, {_SURFACE: root / "wiki"})


def _page(root: Path, name: str) -> Path:
    return root / "wiki" / name


class TestDirtyPagesAreReported:
    """Every name shape, dirtied, must come back as dirty."""

    @pytest.mark.parametrize("name", _ALL_NAMES)
    def test_a_modified_page_is_reported_dirty(self, uncommitted_repo: Path, name: str) -> None:
        page = _page(uncommitted_repo, name)
        page.write_text("locally modified\n", encoding="utf-8")
        assert _store(uncommitted_repo).uncommitted_paths([page]) == [page]

    @pytest.mark.parametrize("name", _ALL_NAMES)
    def test_a_staged_page_is_reported_dirty(self, uncommitted_repo: Path, name: str) -> None:
        page = _page(uncommitted_repo, name)
        page.write_text("staged\n", encoding="utf-8")
        _git_in(uncommitted_repo, "add", "--", f"wiki/{name}")
        assert _store(uncommitted_repo).uncommitted_paths([page]) == [page]

    def test_an_untracked_page_is_reported_dirty(self, uncommitted_repo: Path) -> None:
        page = _page(uncommitted_repo, "brand-new-café.md")
        page.write_text("untracked\n", encoding="utf-8")
        assert _store(uncommitted_repo).uncommitted_paths([page]) == [page]


class TestCleanPagesAreNotReported:
    """The negative control: a clean tree must report nothing, or the tests
    above would pass against an implementation that simply returns every
    path it is handed."""

    def test_a_clean_tree_reports_nothing(self, uncommitted_repo: Path) -> None:
        pages = [_page(uncommitted_repo, name) for name in _ALL_NAMES]
        assert _store(uncommitted_repo).uncommitted_paths(pages) == []

    def test_only_the_dirty_page_is_reported(self, uncommitted_repo: Path) -> None:
        dirty = _page(uncommitted_repo, _NON_ASCII)
        dirty.write_text("modified\n", encoding="utf-8")
        pages = [_page(uncommitted_repo, name) for name in _ALL_NAMES]
        assert _store(uncommitted_repo).uncommitted_paths(pages) == [dirty]

    def test_a_dirty_page_outside_the_queried_set_is_not_reported(
        self, uncommitted_repo: Path
    ) -> None:
        _page(uncommitted_repo, _NON_ASCII).write_text("modified\n", encoding="utf-8")
        assert _store(uncommitted_repo).uncommitted_paths([_page(uncommitted_repo, _ASCII)]) == []


class TestRenameEntriesResolveToTheDestination:
    """A staged rename emits the destination AND the source path; only the
    destination is a page the caller is about to write."""

    def test_a_staged_rename_reports_the_destination(self, uncommitted_repo: Path) -> None:
        source = _page(uncommitted_repo, _NON_ASCII)
        destination = _page(uncommitted_repo, "renamed-café.md")
        _git_in(uncommitted_repo, "mv", "--", f"wiki/{_NON_ASCII}", f"wiki/{destination.name}")
        reported = _store(uncommitted_repo).uncommitted_paths(
            [destination, _page(uncommitted_repo, _ASCII)]
        )
        assert reported == [destination]
        assert not source.exists()

    def test_a_rename_does_not_mark_an_unrelated_sibling_dirty(
        self, uncommitted_repo: Path
    ) -> None:
        _git_in(uncommitted_repo, "mv", "--", f"wiki/{_NON_ASCII}", "wiki/renamed.md")
        # `_SPACED` is untouched by the rename; a parser that mis-consumed the
        # rename's source record could shift and mis-attribute the next entry.
        assert _store(uncommitted_repo).uncommitted_paths([_page(uncommitted_repo, _SPACED)]) == []


class TestFailsClosed:
    """A tree this method cannot interrogate must come back as fully dirty,
    never as clean (the documented fail-CLOSED contract)."""

    def test_a_non_git_tree_reports_every_existing_path(self, tmp_path: Path) -> None:
        root = tmp_path / "knowledge"
        (root / "wiki").mkdir(parents=True)
        page = _page(root, _ASCII)
        page.write_text("no repo here\n", encoding="utf-8")
        assert _store(root).uncommitted_paths([page]) == [page]

    def test_a_path_that_does_not_exist_is_dropped(self, uncommitted_repo: Path) -> None:
        assert (
            _store(uncommitted_repo).uncommitted_paths([_page(uncommitted_repo, "absent.md")]) == []
        )
