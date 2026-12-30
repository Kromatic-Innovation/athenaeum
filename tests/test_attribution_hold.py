# SPDX-License-Identifier: Apache-2.0
"""The attribution files in the unconfigured fallback stay out of commits, whatever
happens to the ignore file beside them.

Only the store's own readable ``athenaeum.yaml`` releases them, by naming ``excluded`` as
the place for private records. Synthetic fixtures only.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from athenaeum import librarian, pii_attribution, storage
from athenaeum.storage import facade_for, keep_local, load_config, routing
from athenaeum.storage.attribution_files import ATTRIBUTION_LEDGERS
from athenaeum.storage.backends import git as git_backend
from athenaeum.sync_integrate import SyncSettings, push_after_compile, sync_before_compile
from tests.fixtures.two_clone_harness import Install, TwoCloneHarness, make_two_clone_harness
from tests.test_attribution_private_place import (
    COMMITS,
    MAPPED,
    OLD_KEY,
    VAULT,
    _committed_paths,
    _context,
    _git,
    _key,
    _knowledge,
    _leave_old_files,
    _park,
    _snapshot,
)

PAGE = "---\nuid: base\nname: Base\ntype: concept\n---\nbase\n"


def _private(paths: set[str]) -> list[str]:
    return sorted(p for p in paths if "_attribution" in p)


def _run(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    return librarian.run(facade_for(root))


# -- the ignore file is gone, or somebody else's -------------------------------


@pytest.mark.parametrize("commit", COMMITS[:-1])
@pytest.mark.parametrize("ignore", [None, "*.tmp\n"])
def test_no_commit_needs_the_ignore_file(
    tmp_path: Path, commit: Any, ignore: str | None
) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    for name in ATTRIBUTION_LEDGERS:
        (root / "excluded" / name).write_text("{}\n")
    path = root / "excluded" / ".gitignore"
    path.unlink()
    if ignore is not None:
        path.write_text(ignore)
    commit(root)
    committed = _committed_paths(root)
    assert "wiki/uid-dana-dana-example.md" in committed
    assert _private(committed) == []


def test_a_run_after_the_ignore_file_was_deleted_commits_nothing_and_puts_it_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    (root / "excluded" / ".gitignore").unlink()
    assert _run(root, tmp_path, monkeypatch) == 0
    _snapshot(root)
    assert _private(_committed_paths(root)) == []
    assert keep_local.is_marked(root / "excluded")


def test_a_stash_of_a_tracked_ignore_file_releases_nothing(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    (root / "excluded").mkdir()
    (root / "excluded" / ".gitignore").write_text("*.tmp\n")
    _snapshot(root)
    _park(_context(root))
    _git(root, "stash")
    assert not keep_local.is_marked(root / "excluded")
    (root / "wiki" / "new.md").write_text(PAGE)
    assert _snapshot(root) is not None
    assert _private(_committed_paths(root)) == []


# -- a sync --------------------------------------------------------------------


@pytest.fixture
def shared(tmp_path: Path) -> TwoCloneHarness:
    return make_two_clone_harness(
        tmp_path,
        seed={
            "athenaeum.yaml": "{}\n",
            "wiki/base.md": PAGE,
            "raw/.gitkeep": "",
            "excluded/.gitignore": "*.tmp\n",
        },
    )


def _sync_and_push(inst: Install) -> None:
    report = sync_before_compile(inst.root, inst.branch, SyncSettings())
    assert report.integrate.ok, report
    (inst.root / "wiki" / "after.md").write_text(PAGE.replace("base", "after"))
    git_backend.commit_repo(inst.root, "compile")
    push_after_compile(inst.root, inst.branch, SyncSettings(), report)


def test_a_sync_that_takes_the_remote_ignore_file_pushes_nothing(
    shared: TwoCloneHarness,
) -> None:
    _park(_context(shared.second.root))
    shared.first.commit("excluded/.gitignore", "*.tmp\n*.bak\n")
    assert shared.first.push().ok
    _sync_and_push(shared.second)
    assert not keep_local.is_marked(shared.second.root / "excluded")
    assert "wiki/after.md" in _committed_paths(shared.remote)
    assert _private(_committed_paths(shared.remote)) == []
    assert _private(_committed_paths(shared.second.root)) == []


def test_the_ignore_file_comes_back_after_a_sync(shared: TwoCloneHarness) -> None:
    root = shared.second.root
    _park(_context(root))
    (root / "excluded" / ".gitignore").write_text("*.tmp\n*.bak\n")
    storage.move_old_attribution_files(facade_for(root), load_config(root), "pii")
    assert keep_local.is_marked(root / "excluded")
    assert "*.bak" in (root / "excluded" / ".gitignore").read_text()


@pytest.mark.parametrize("marked", [True, False])
def test_a_remote_that_tracks_a_key_does_not_replace_the_one_here(
    shared: TwoCloneHarness, marked: bool
) -> None:
    root = shared.second.root
    context = _context(root)
    parked = _park(context)
    if not marked:
        (root / "excluded" / ".gitignore").write_text("*.tmp\n")
    name = "excluded/_attribution/_key"
    path = shared.first.root / name
    path.parent.mkdir(parents=True)
    path.write_text("cd" * 32 + "\n")
    _git(shared.first.root, "add", "-f", name)
    _git(shared.first.root, "commit", "-qm", "a key committed by hand")
    assert shared.first.push().ok
    sync_before_compile(root, shared.second.branch, SyncSettings())
    assert _key(root / "excluded") == context.value_key_secret.hex()
    assert parked.is_file()
    git_backend.commit_repo(root, "compile")
    assert context.value_key_secret.hex() not in _git(root, "log", "--all", "-p")


# -- what releases the hold ----------------------------------------------------


def test_a_repository_nobody_opened_a_store_for_holds_them(tmp_path: Path) -> None:
    root = tmp_path / "somewhere"
    for rel in ("excluded/_attribution/_key", "wiki/_attribution/_key", "wiki/a.md"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x\n")
    _git(tmp_path, "init", "-q", str(root))
    git_backend.commit_repo(root, "x")
    assert _committed_paths(root) == {"wiki/a.md"}


def test_with_no_answer_at_all_they_are_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge(tmp_path, MAPPED)
    _context(root)

    def broken(_folder: Path) -> Any:
        raise RuntimeError("no answer")

    for answer in (None, broken):
        monkeypatch.setattr(keep_local, "_PLACE_OF", answer)
        (root / "wiki" / "new.md").write_text(f"{answer}\n")
        _snapshot(root)
        assert _private(_committed_paths(root)) == []


def test_settings_nobody_can_resolve_hold_them(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, "storage:\n  mapping:\n    pii: no-such-place\n")
    (root / "excluded" / "_attribution").mkdir(parents=True)
    (root / "excluded" / "_attribution" / "_key").write_text("x\n")
    git_backend.commit_repo(root, "x")
    assert _private(_committed_paths(root)) == []


def test_a_store_that_chose_excluded_commits_them(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, MAPPED)
    _park(_context(root))
    _snapshot(root)
    assert "excluded/_attribution/_key" in _committed_paths(root)


def test_a_chosen_location_that_is_only_named_excluded_commits_them(tmp_path: Path) -> None:
    """A location of the operator's own, elsewhere on disk, in a repository of its own."""
    place = tmp_path / "elsewhere" / "excluded"
    place.mkdir(parents=True)
    _git(tmp_path, "init", "-q", str(place))
    root = _knowledge(
        tmp_path, VAULT.replace("surface_root: vault", f"surface_root: {place}")
    )
    _park(_context(root))
    git_backend.commit_repo(place, "x")
    assert "_attribution/_key" in _committed_paths(place)


def test_a_fallback_that_is_a_link_to_its_own_repository_is_held(tmp_path: Path) -> None:
    place = tmp_path / "elsewhere"
    place.mkdir()
    _git(tmp_path, "init", "-q", str(place))
    root = _knowledge(tmp_path)
    (root / "excluded").symlink_to(place)
    _park(_context(root))
    (place / ".gitignore").unlink()
    (place / "other.md").write_text("mine\n")
    git_backend.commit_repo(place, "x")
    assert _committed_paths(place) == {"other.md"}


def test_a_file_of_the_users_own_is_committed(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    names = {f"{d}/_attribution-foo.md" for d in ("excluded", "wiki")}
    for name in names:
        (root / name).write_text("mine\n")
    (root / "notes" / "_attribution").mkdir(parents=True)
    (root / "notes" / "_attribution" / "a.md").write_text("mine\n")
    ignored = _git(root, "status", "--porcelain", "--ignored", "-uall")
    assert "excluded/_attribution/_key" in ignored
    assert "!! excluded/_attribution-foo.md" not in ignored
    _snapshot(root)
    assert names | {"notes/_attribution/a.md"} <= _committed_paths(root)


def test_a_half_written_ledger_is_held_too(tmp_path: Path) -> None:
    """A killed process leaves ``<name>.<random>.tmp`` beside the file it was writing."""
    root = _knowledge(tmp_path)
    _park(_context(root))
    (root / "excluded" / "_attribution_log.jsonl.x1y2.tmp").write_text("{}\n")
    assert not _git(root, "status", "--porcelain", "excluded")
    (root / "excluded" / ".gitignore").unlink()
    _snapshot(root)
    assert _private(_committed_paths(root)) == []


def test_a_store_below_a_folder_of_that_name(tmp_path: Path) -> None:
    """The commit functions of the repository around the store hold them too."""
    outer = tmp_path / "repo"
    root = _knowledge(outer / "_attribution")
    shutil.rmtree(root / ".git")
    _git(outer, "init", "-q")
    _git(outer, "config", "user.name", "Test")
    _git(outer, "config", "user.email", "test@example.com")
    _park(_context(root))
    (root / "excluded" / ".gitignore").unlink()
    _snapshot(outer)
    committed = _committed_paths(outer)
    assert committed and not {p for p in committed if "/excluded/_attribution" in p}


# -- the marker decides nothing else -------------------------------------------


def test_mapping_pii_later_finds_the_files_without_the_ignore_file(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    context = _context(root)
    parked = _park(context)
    (root / "excluded" / ".gitignore").unlink()
    (root / "athenaeum.yaml").write_text(VAULT)
    assert _context(root).value_key_secret == context.value_key_secret
    assert pii_attribution.read_suspect(root / "vault", parked.stem) is not None
    assert not (root / "excluded" / "_attribution").exists()


def test_moving_committed_files_to_a_chosen_place_records_the_deletion(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, MAPPED)
    _park(_context(root))
    _snapshot(root)
    assert "excluded/_attribution/_key" in _git(root, "ls-files")
    (root / "athenaeum.yaml").write_text(VAULT)
    _context(root)
    _snapshot(root)
    tracked = _git(root, "ls-files").splitlines()
    assert "vault/_attribution/_key" in tracked
    assert "excluded/_attribution/_key" not in tracked


# -- the steps around a pull and a push ----------------------------------------


@pytest.mark.parametrize("with_rev", [True, False])
def test_a_pull_keeps_the_key_in_use_here(shared: TwoCloneHarness, with_rev: bool) -> None:
    """The remote tracks a key and parked values; git would write them over an ignored file."""
    root = shared.second.root
    context = _context(root)
    parked = _park(context)
    ledger = root / "excluded" / ATTRIBUTION_LEDGERS[0]
    ledger.write_text('{"mine":1}\n')
    before = {p: p.read_bytes() for p in (parked, ledger)}
    _snapshot(root)  # the ignore rules, so the files stay ignored during the pull
    assert shared.second.push().ok
    assert git_backend.pull_branch(shared.first.root, "origin", shared.first.branch).ok
    for rel in (
        "excluded/_attribution/_key",
        str(parked.relative_to(root)),
        str(ledger.relative_to(root)),
    ):
        path = shared.first.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("cd" * 32 + "\n")
        _git(shared.first.root, "add", "-f", rel)
    _git(shared.first.root, "commit", "-qm", "committed by hand")
    assert shared.first.push().ok
    rev = shared.second.fetch() if with_rev else None
    pulled = git_backend.pull_branch(root, "origin", shared.second.branch, rev=rev)
    assert pulled.ok, pulled
    assert "committed by hand" in _git(root, "log", "--format=%s")
    assert _key(root / "excluded") == context.value_key_secret.hex()
    assert {p: p.read_bytes() for p in before} == before


def test_a_pull_that_deletes_the_files_leaves_them_here(shared: TwoCloneHarness) -> None:
    """Another machine moved the old files and committed the deletion before this one did."""
    root = shared.first.root
    name = "wiki/_attribution/_key"
    shared.first.commit(name, "ab" * 32 + "\n")
    assert shared.first.push().ok
    second = shared.second.root
    assert git_backend.pull_branch(second, "origin", shared.second.branch).ok
    _git(root, "rm", "-q", name)
    _git(root, "commit", "-qm", "moved")
    assert shared.first.push().ok
    assert git_backend.pull_branch(second, "origin", shared.second.branch).ok
    assert _key(second / "wiki") == "ab" * 32


def test_a_run_moves_old_files_that_its_pull_brought(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    root = _knowledge(tmp_path)
    monkeypatch.setattr(
        librarian, "_maybe_pull_before_run", lambda *_a, **_k: _leave_old_files(root) and None
    )
    assert librarian.run(facade_for(root), pull_before_run=True) == 0
    assert _key(root / "excluded") == OLD_KEY
    assert not (root / "wiki" / "_attribution").exists()


def test_the_ignore_rules_come_back_after_a_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    ignore = root / "excluded" / ".gitignore"
    monkeypatch.setattr(librarian, "_push_after_run", lambda *_a, **_k: ignore.unlink())
    librarian._maybe_push_after_run(
        facade_for(root),
        config=load_config(root),
        push_after_run=True,
        dry_run=False,
        head_at_start=None,
    )
    assert keep_local.is_marked(root / "excluded")


def test_defaults_that_stand_in_for_a_broken_file_are_not_remembered(tmp_path: Path) -> None:
    """They choose no place, which would pass for "this store uses the fallback"."""
    place = tmp_path / "elsewhere"
    place.mkdir()
    root = _knowledge(tmp_path, MAPPED)
    (root / "excluded").symlink_to(place)
    (root / "athenaeum.yaml").write_text("storage: [")
    routing.note_private_root(load_config(root), root)
    assert routing._place_of(place) is keep_local.PlaceOf.UNKNOWN


# -- folder names in another case, and whole folders ---------------------------


@pytest.mark.parametrize("folder", ["Wiki", "Excluded", "EXCLUDED"])
def test_a_folder_named_in_another_case_is_held(tmp_path: Path, folder: str) -> None:
    root = tmp_path / "knowledge"
    (root / folder / "_attribution").mkdir(parents=True)
    (root / folder / "_attribution" / "_key").write_text("x\n")
    (root / folder / "page.md").write_text("x\n")
    _git(tmp_path, "init", "-q", str(root))
    git_backend.commit_repo(root, "x")
    assert _committed_paths(root) == {f"{folder}/page.md"}
    assert keep_local.files_in(root) == [f"{folder}/_attribution/_key"]


@pytest.mark.parametrize("name", ["excluded", "excluded/_attribution"])
@pytest.mark.parametrize("message", ["move", None])
def test_a_folder_that_holds_them_is_not_moved_in_git(
    tmp_path: Path, name: str, message: str | None
) -> None:
    root = _knowledge(tmp_path)
    parked = _park(_context(root))
    (root / "excluded" / "other.md").write_text("mine\n")
    _snapshot(root)
    before = _git(root, "status", "--porcelain")
    with pytest.raises(storage.HistoryError, match="stay on this machine"):
        storage.repository(root).move_path(root / name, root / "wiki" / "moved", message)
    assert parked.is_file()
    assert _git(root, "status", "--porcelain") == before


def test_a_chosen_folder_can_still_be_moved(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, MAPPED)
    _park(_context(root))
    _snapshot(root)
    storage.repository(root).move_path(root / "excluded", root / "archive", "move")
    assert "archive/_attribution/_key" in _git(root, "ls-files")


# -- a push that would send them -----------------------------------------------

UNPUSHED = "nobody has pushed yet"


def _commit_a_key(inst: Install, name: str) -> None:
    path = inst.root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ab" * 32 + "\n")
    _git(inst.root, "add", "-f", name)
    _git(inst.root, "commit", "-qm", "an earlier version")
    _git(inst.root, "rm", "-qf", name)
    _git(inst.root, "commit", "-qm", "moved since")


@pytest.mark.parametrize("name", ["wiki/_attribution/_key", "excluded/_attribution_log.jsonl"])
@pytest.mark.parametrize("upstream", [True, False])
def test_a_push_that_sends_them_warns_and_still_pushes(
    shared: TwoCloneHarness, caplog: pytest.LogCaptureFixture, name: str, upstream: bool
) -> None:
    inst = shared.first
    _commit_a_key(inst, name)
    repo = storage.repository(inst.root)
    assert repo.push(branch=inst.branch, upstream=upstream).ok
    assert UNPUSHED in caplog.text and "ab" * 32 not in caplog.text
    assert name in _committed_paths(shared.remote)
    caplog.clear()
    inst.commit("wiki/later.md", PAGE)
    assert repo.push(branch=inst.branch, upstream=upstream).ok
    assert UNPUSHED not in caplog.text


def test_a_push_says_nothing_about_files_the_store_chose_to_commit(
    shared: TwoCloneHarness, caplog: pytest.LogCaptureFixture
) -> None:
    inst = shared.first
    inst.commit("athenaeum.yaml", MAPPED)
    inst.commit("notes/_attribution/a.md", "mine\n")
    _commit_a_key(inst, "excluded/_attribution/_key")
    assert storage.repository(inst.root).push(branch=inst.branch).ok
    assert UNPUSHED not in caplog.text


def test_a_check_that_fails_is_said_and_does_not_stop_the_push(
    shared: TwoCloneHarness, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    inst = shared.first
    _commit_a_key(inst, "wiki/_attribution/_key")

    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("no answer")

    monkeypatch.setattr(keep_local, "private_paths", broken, raising=False)
    assert storage.repository(inst.root).push(branch=inst.branch).ok
    assert "could not check" in caplog.text and "RuntimeError" in caplog.text
    assert "wiki/_attribution/_key" in _committed_paths(shared.remote)
