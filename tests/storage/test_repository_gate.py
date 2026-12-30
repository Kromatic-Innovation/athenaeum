# SPDX-License-Identifier: Apache-2.0
"""Who a ``storage.repository(path)`` call asks (athenaeum#3513): the same stores whether
or not their facades are still alive, and only the locations a path-scoped read covers."""

from __future__ import annotations

import gc
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import facade as facade_module
from athenaeum.storage.backends import git as git_module
from athenaeum.storage.backends.git import Repository
from tests.storage.facade_support import RecordingAuthorizer, _store_locations  # noqa: F401
from tests.storage.test_git_backend import git, init_repo
from tests.storage.test_repository import commit_all, write

HOME = storage.DEFAULT_ADAPTER_NAME
GIT = {"storage": {"history": "git"}}


def _knowledge(tmp_path: Path, **options: Any) -> tuple[Path, str]:
    """A knowledge root with one committed raw file and one committed off-corpus file.

    Returns the root and the off-corpus location's name. The facade is dropped here:
    nothing but the process's own record of the open keeps the store answerable.
    """
    root = tmp_path / "knowledge"
    store = storage.open_facade(GIT, root, create=True, cache_dir=tmp_path / "cache", **options)
    excluded = next(name for name in store.locations() if name != HOME)
    inner = Path(store._locations[excluded].root)
    assert inner.parent.samefile(root)
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "T")
    write(root / "raw" / "a.md", "raw\n")
    write(inner / "x.md", "kept out\n")
    git(root, "add", "-f", "--", "raw/a.md", f"{inner.name}/x.md")
    git(root, "commit", "-q", "-m", "seed")
    return root, excluded


def _handle(root: Path) -> Repository:
    found = storage.repository(root)
    assert found is not None
    return found


def _refused_on(call: Any) -> str:
    with pytest.raises(storage.AccessDenied) as refused:
        call()
    assert refused.value.op == "history.read"
    return str(refused.value.location)


def _answers(repo: Repository, inner: str) -> dict[str, Any]:
    """What a non-owner caller gets from each kind of read: a value or the refusing location.

    ``system:serve`` holds no vault grant, as the anonymous caller did before athenaeum#3225
    made a call with no caller a refusal."""

    def outcome(call: Any) -> Any:
        try:
            return call()
        except storage.AccessDenied as refused:
            return ("refused", refused.op, refused.location)

    with acting_as(Caller.system("serve")):
        return {
            "raw listing": outcome(lambda: repo.tracked_paths("raw")),
            "raw read": outcome(lambda: repo.read_path_at("raw/a.md", "HEAD")),
            "inner listing": outcome(lambda: repo.tracked_paths(inner)),
            "inner read": outcome(lambda: repo.read_path_at(f"{inner}/x.md", "HEAD")),
            "whole listing": outcome(repo.tracked_paths),
            "head": outcome(repo.head),
        }


# -- determinism ---------------------------------------------------------------------------


def test_the_answer_is_the_same_with_and_without_a_garbage_collection(tmp_path: Path) -> None:
    """The store's facade was dropped. Whether the collector has taken it yet decides
    nothing: before, a facade left uncollected refused a raw read and a collected one
    let every call through unasked."""
    root, excluded = _knowledge(tmp_path)
    repo = _handle(root)
    inner = next(p.split("/")[0] for p in git(root, "ls-files").split() if p.endswith("x.md"))

    before = _answers(repo, inner)
    gc.collect()
    after = _answers(repo, inner)
    gc.collect()
    again = _answers(repo, inner)

    refusal = ("refused", "history.read", excluded)
    assert before == {
        "raw listing": ["raw/a.md"],
        "raw read": b"raw\n",
        "inner listing": refusal,
        "inner read": refusal,
        "whole listing": refusal,
        "head": refusal,
    }
    assert after == before and again == before


def test_a_dropped_store_is_asked_once_per_call_however_often_it_is_reopened(
    tmp_path: Path,
) -> None:
    authorizer = RecordingAuthorizer()
    root, _excluded = _knowledge(tmp_path, authorizer=authorizer)
    repo = _handle(root)
    counts = []
    for _ in range(3):
        authorizer.asked.clear()
        with acting_as(Caller.system("cli")):
            repo.read_path_at("raw/a.md", "HEAD")
        counts.append([(op, where) for _, op, where in authorizer.asked])
        gc.collect()
    assert counts == [[("history.read", HOME)]] * 3


def test_a_store_opened_the_same_way_twice_is_asked_once(tmp_path: Path) -> None:
    authorizer = RecordingAuthorizer()
    root, _excluded = _knowledge(tmp_path, authorizer=authorizer)
    held = [
        storage.open_facade(GIT, root, cache_dir=tmp_path / "cache", authorizer=authorizer)
        for _ in range(2)
    ]
    authorizer.asked.clear()
    with acting_as(Caller.system("cli")):
        _handle(root).read_path_at("raw/a.md", "HEAD")
    assert [(op, where) for _, op, where in authorizer.asked] == [("history.read", HOME)]
    assert len(held) == 2


def test_a_root_that_can_no_longer_be_reopened_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A description that fell out of the table is a refusal, never a silent pass."""
    root, _excluded = _knowledge(tmp_path)
    repo = _handle(root)
    gc.collect()
    with facade_module._RETAINED_LOCK:
        mine = {
            key: value
            for key, value in facade_module._DESCRIBED.items()
            if value[0].knowledge_root.resolve() == root.resolve()
        }
    assert mine
    kept = dict(facade_module._DESCRIBED)
    forgotten = {registry: {uid} for (_text, uid), (_d, registry) in mine.items()}
    monkeypatch.setattr(facade_module, "_FORGOTTEN", forgotten)
    try:
        for key in mine:
            del facade_module._DESCRIBED[key]
        for key in [k for k, f in facade_module._RETAINED.items() if f._knowledge_root == root]:
            del facade_module._RETAINED[key]
        gc.collect()
        with acting_as(Caller.system("cli")):
            for call in (repo.head, lambda: repo.read_path_at("raw/a.md", "HEAD")):
                with pytest.raises(storage.local.LocalRefusal, match="restart the process"):
                    call()
    finally:
        facade_module._DESCRIBED.clear()
        facade_module._DESCRIBED.update(kept)
    with acting_as(Caller.system("cli")):  # reopenable again: asked, and granted
        assert repo.head() is not None


def test_a_store_that_fails_to_reopen_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _excluded = _knowledge(tmp_path)
    repo = _handle(root)
    gc.collect()
    for key in [k for k, f in facade_module._RETAINED.items() if f._knowledge_root == root]:
        del facade_module._RETAINED[key]
    gc.collect()

    def broken(description: Any) -> Any:
        raise OSError("the store is gone")

    monkeypatch.setattr(facade_module, "_revive", broken)
    with acting_as(Caller.system("cli")):
        with pytest.raises(storage.local.LocalRefusal, match="could not be reopened"):
            repo.read_path_at("raw/a.md", "HEAD")


# -- scoping -------------------------------------------------------------------------------


def test_a_raw_read_is_not_refused_by_an_unrelated_location(tmp_path: Path) -> None:
    """Only the location that holds the named path is asked, and about that read only."""
    authorizer = RecordingAuthorizer()
    root, excluded = _knowledge(tmp_path, authorizer=authorizer)
    store = storage.open_facade(GIT, root, cache_dir=tmp_path / "cache", authorizer=authorizer)
    authorizer.deny = {("history.read", excluded)}
    authorizer.asked.clear()
    repo = _handle(root)
    with acting_as(Caller.system("cli")):
        assert repo.tracked_paths("raw") == ["raw/a.md"]
        assert repo.tracked_paths(root / "raw") == ["raw/a.md"]
        assert repo.read_path_at("raw/a.md", "HEAD") == b"raw\n"
        assert {(op, where) for _, op, where in authorizer.asked} == {("history.read", HOME)}
        assert _refused_on(repo.head) == excluded  # the whole repository still is
    assert store.locations()


@pytest.mark.parametrize("spelling", ["relative", "absolute", "dotted", "symlinked"])
def test_a_path_inside_a_refused_location_is_refused(tmp_path: Path, spelling: str) -> None:
    authorizer = RecordingAuthorizer()
    root, excluded = _knowledge(tmp_path, authorizer=authorizer)
    authorizer.deny = {("history.read", excluded)}
    inner = Path(next(p for p in git(root, "ls-files").split() if p.endswith("x.md"))).parent
    if spelling == "symlinked":
        (root / "raw" / "door").symlink_to(root / inner, target_is_directory=True)
    where: Any = {
        "relative": str(inner),
        "absolute": root / inner,
        "dotted": f"raw/../{inner}",
        "symlinked": "raw/door",
    }[spelling]
    repo = _handle(root)
    with acting_as(Caller.system("cli")):
        assert _refused_on(lambda: repo.tracked_paths(where)) == excluded
        assert _refused_on(lambda: repo.read_path_at(Path(where) / "x.md", "HEAD")) == excluded
        assert _refused_on(lambda: repo.read_path_at(Path(where) / "gone.md", "HEAD")) == excluded


def test_a_listing_that_covers_a_refused_location_is_refused(tmp_path: Path) -> None:
    """A prefix above a location would list that location's paths: refused, not filtered.
    The unscoped listing and the repository root as a prefix cover every location."""
    top = init_repo(tmp_path / "top")
    write(top / "part" / "kb" / "wiki" / "secret.md", "kept\n")
    write(top / "other" / "x.md", "x\n")
    commit_all(top, "one")
    authorizer = RecordingAuthorizer(deny_all=True)
    storage.open_facade(
        {"storage": {"history": "none"}},
        top / "part" / "kb",
        create=True,
        cache_dir=tmp_path / "cache",
        authorizer=authorizer,
    )
    repo = _handle(top)
    with acting_as(Caller.system("cli")):
        for covering in ("part", "part/kb", "part/kb/wiki", ".", top):
            asked = len(authorizer.asked)
            with pytest.raises(storage.AccessDenied):
                repo.tracked_paths(covering)
            assert len(authorizer.asked) > asked, covering
        with pytest.raises(storage.AccessDenied):
            repo.tracked_paths()
        with pytest.raises(storage.AccessDenied):
            repo.read_path_at("part/kb/wiki/secret.md", "HEAD")
        asked = len(authorizer.asked)
        assert repo.tracked_paths("other") == ["other/x.md"]
        assert repo.read_path_at("other/x.md", "HEAD") == b"x\n"
        assert len(authorizer.asked) == asked  # no location holds or lies below it


def test_a_path_outside_the_repository_is_judged_after_the_whole_repository(
    tmp_path: Path,
) -> None:
    """A caller the repository refuses is refused before it learns a path leaves it."""
    authorizer = RecordingAuthorizer()
    root, excluded = _knowledge(tmp_path, authorizer=authorizer)
    authorizer.deny = {("history.read", excluded)}
    repo = _handle(root)
    outside = tmp_path / "elsewhere.md"
    with acting_as(Caller.system("cli")):
        assert _refused_on(lambda: repo.read_path_at(outside, "HEAD")) == excluded
        assert _refused_on(lambda: repo.tracked_paths(outside)) == excluded
        authorizer.deny = set()
        with pytest.raises(ValueError):
            repo.read_path_at(outside, "HEAD")


def test_every_other_call_still_asks_about_the_whole_repository(tmp_path: Path) -> None:
    """Scoping is for the two reads that name where they read. Nothing else is narrowed."""
    authorizer = RecordingAuthorizer()
    root, excluded = _knowledge(tmp_path, authorizer=authorizer)
    authorizer.deny = {("history.read", excluded)}
    repo = _handle(root)
    with acting_as(Caller.system("cli")):
        for call in (
            repo.head,
            repo.is_clean,
            lambda: repo.list_paths_at("HEAD", "raw"),
            lambda: repo.content_id_at("raw/a.md", "HEAD"),
            lambda: repo.log("raw/a.md"),
            lambda: repo.uncommitted(["raw/a.md"]),
            lambda: repo.is_ignored("raw/a.md"),
        ):
            assert _refused_on(call) == excluded


# -- a path git reads where the working tree no longer is (review of athenaeum#3545) ------


@pytest.mark.parametrize("leads_to", ["a granted location", "a directory in no location"])
def test_a_symlink_inside_a_refused_location_does_not_move_the_question(
    tmp_path: Path, leads_to: str
) -> None:
    """Git reads the tree path as spelled. A directory of the refused location that the
    working tree now has as a symlink to somewhere granted is still that location's
    history: the call asks about the whole repository and is refused."""
    authorizer = RecordingAuthorizer()
    root, excluded = _knowledge(tmp_path, authorizer=authorizer)
    inner = Path(next(p for p in git(root, "ls-files").split() if p.endswith("x.md"))).parent
    write(root / inner / "sub" / "secret.md", "kept out\n")
    git(root, "add", "-f", "--", f"{inner}/sub/secret.md")
    git(root, "commit", "-q", "-m", "secret")
    shutil.rmtree(root / inner / "sub")
    target = root / "raw" if leads_to == "a granted location" else tmp_path / "nowhere"
    target.mkdir(exist_ok=True)
    (root / inner / "sub").symlink_to(target, target_is_directory=True)
    authorizer.deny = {("history.read", excluded)}
    repo = _handle(root)
    with acting_as(Caller.system("cli")):
        for where in (f"{inner}/sub", root / inner / "sub"):
            for call in (
                lambda: repo.read_path_at(Path(where) / "secret.md", "HEAD"),
                lambda: repo.read_path_at(Path(where) / "never-there.md", "HEAD"),
                lambda: repo.tracked_paths(where),
            ):
                assert _refused_on(call) == excluded


def test_a_read_of_many_paths_asks_about_each_and_reads_no_refused_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorizer = RecordingAuthorizer()
    root, excluded = _knowledge(tmp_path, authorizer=authorizer)
    write(root / "raw" / "b.md", "b\n")
    commit_all(root, "b")
    inner = next(p.parent.name for p in root.glob("*/x.md"))
    paths = ["raw/a.md", f"{inner}/x.md", "raw/gone.md", "raw/b.md"]
    repo = _handle(root)
    with acting_as(Caller.system("cli")):
        authorizer.deny = {("history.read", excluded)}
        authorizer.asked.clear()
        for path in paths:
            try:
                repo.read_path_at(path, "HEAD")
            except storage.AccessDenied:
                pass
        one_by_one = list(authorizer.asked)
        authorizer.asked.clear()
        read: list[str] = []
        real = git_module.read_files_at_revision
        monkeypatch.setattr(
            git_module,
            "read_files_at_revision",
            lambda at, rev, rels: real(at, rev, (read.append(rel) or rel for rel in rels)),
        )
        refused: list[str] = []
        found = list(repo.read_paths_at(paths, "HEAD", on_refused=refused.append))
        # Every path first, then each path that may be read once more, before its read.
        assert authorizer.asked[: len(one_by_one)] == one_by_one
        again = authorizer.asked[len(one_by_one) :]
        authorizer.asked.clear()
        for path in ("raw/a.md", "raw/b.md"):
            repo.read_path_at(path, "HEAD")
        assert again == authorizer.asked != []
        assert refused == [f"{inner}/x.md", "raw/gone.md"]
        assert found == [("raw/a.md", b"raw\n"), ("raw/b.md", b"b\n")]
        assert read == ["raw/a.md", "raw/b.md"]
        assert _refused_on(lambda: repo.read_paths_at(paths, "HEAD")) == excluded


def test_access_withdrawn_during_a_read_of_many_paths_refuses_the_rest(tmp_path: Path) -> None:
    authorizer = RecordingAuthorizer()
    root, _ = _knowledge(tmp_path, authorizer=authorizer)
    for name in ("b", "c"):
        write(root / "raw" / f"{name}.md", f"{name}\n")
    commit_all(root, "more")
    paths = ["raw/a.md", "raw/b.md", "raw/c.md"]
    repo = _handle(root)
    with acting_as(Caller.system("cli")):
        refused: list[str] = []
        reading = repo.read_paths_at(paths, "HEAD", on_refused=refused.append)
        raising = repo.read_paths_at(paths, "HEAD")
        assert next(reading) == next(raising) == ("raw/a.md", b"raw\n")
        authorizer.deny = {("history.read", HOME)}
        assert list(reading) == [] and refused == ["raw/b.md", "raw/c.md"]
        assert _refused_on(lambda: next(raising)) == HOME


def test_a_path_that_is_not_in_the_working_tree_asks_about_the_whole_repository(
    tmp_path: Path,
) -> None:
    """Absent from the working tree, a path cannot be placed in a location by where it
    is; and present-or-absent must not be readable off the kind of answer."""
    authorizer = RecordingAuthorizer()
    root, excluded = _knowledge(tmp_path, authorizer=authorizer)
    inner = Path(next(p for p in git(root, "ls-files").split() if p.endswith("x.md"))).parent
    (root / "raw" / "link.md").symlink_to(root / inner / "x.md")
    authorizer.deny = {("history.read", excluded)}
    repo = _handle(root)
    with acting_as(Caller.system("cli")):
        for call in (
            lambda: repo.read_path_at("raw/never-there.md", "HEAD"),
            lambda: repo.read_path_at("raw/a.md/below", "HEAD"),
            lambda: repo.read_path_at("raw/link.md", "HEAD"),
            lambda: repo.read_path_at(f"{inner}/never-there.md", "HEAD"),
            lambda: repo.tracked_paths("never-there"),
            lambda: repo.tracked_paths(":(glob)**"),
            lambda: repo.tracked_paths(":(top)"),
            lambda: repo.read_path_at(f":(icase){inner}/x.md", "HEAD"),
        ):
            assert _refused_on(call) == excluded
        authorizer.deny = set()
        assert repo.read_path_at("raw/never-there.md", "HEAD") is None
        assert repo.tracked_paths(":(glob)**") == []  # a name, never a pattern


def test_a_case_alias_of_a_refused_location_is_refused(tmp_path: Path) -> None:
    """Whether or not the volume folds case, another spelling never reaches the refused
    location's paths: it is that location (and asked), or it is a name that is not there."""
    authorizer = RecordingAuthorizer()
    root, excluded = _knowledge(tmp_path, authorizer=authorizer)
    inner = Path(next(p for p in git(root, "ls-files").split() if p.endswith("x.md"))).parent
    authorizer.deny = {("history.read", excluded)}
    alias = str(inner).swapcase()
    repo = _handle(root)
    with acting_as(Caller.system("cli")):
        assert _refused_on(lambda: repo.read_path_at(f"{alias}/x.md", "HEAD")) == excluded
        assert _refused_on(lambda: repo.tracked_paths(alias)) == excluded


def test_a_refusal_while_reopening_a_store_is_passed_on_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, excluded = _knowledge(tmp_path)
    repo = _handle(root)
    gc.collect()
    for key in [k for k, f in facade_module._RETAINED.items() if f._knowledge_root == root]:
        del facade_module._RETAINED[key]
    gc.collect()

    def refusing(description: Any) -> Any:
        raise storage.AccessDenied("history.read", excluded, "no")

    monkeypatch.setattr(facade_module, "_revive", refusing)
    with acting_as(Caller.system("cli")):
        assert _refused_on(lambda: repo.read_path_at("raw/a.md", "HEAD")) == excluded


# -- a forgotten root that cannot be resolved (the CI flake after athenaeum#3545) ---------


@pytest.fixture
def reopen_tables() -> Any:
    """The process's reopen tables as they were, whatever the test forgets."""
    saved = (
        dict(facade_module._DESCRIBED),
        {root: set(uids) for root, uids in facade_module._FORGOTTEN.items()},
        list(facade_module._FORGOTTEN_TOKENS),
        {root: set(places) for root, places in facade_module._FORGOTTEN_PLACES.items()},
        {key: set(places) for key, places in facade_module._DESCRIBED_PLACES.items()},
        dict(facade_module._FORGOTTEN_DESCRIPTIONS),
    )
    yield
    for table, was in zip(
        (
            facade_module._DESCRIBED,
            facade_module._FORGOTTEN,
            facade_module._FORGOTTEN_TOKENS,
            facade_module._FORGOTTEN_PLACES,
            facade_module._DESCRIBED_PLACES,
            facade_module._FORGOTTEN_DESCRIPTIONS,
        ),
        saved,
    ):
        table.clear()
        table.extend(was) if isinstance(table, list) else table.update(was)  # type: ignore[union-attr]


def _forget_everything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Push every description out of the table, as enough later openings would."""
    gc.collect()
    for key in list(facade_module._RETAINED):
        del facade_module._RETAINED[key]
    gc.collect()
    monkeypatch.setattr(facade_module, "_DESCRIBED_MAX", 2)
    storage.open_facade(
        {"storage": {"history": "none"}},
        tmp_path / "pressure",
        create=True,
        cache_dir=tmp_path / "pressure-cache",
    )
    monkeypatch.undo()
    gc.collect()


def test_a_forgotten_root_spelled_through_a_missing_directory_refuses_only_its_own_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reopen_tables: None, repo_elsewhere: Any
) -> None:
    """A store opened as ``t/new/../k`` (``new`` never existed) lives at ``t/k``. Once its
    description is forgotten, the kernel cannot resolve that spelling at all; that must
    not read as "it may be anywhere" and refuse every repository in the process."""
    (tmp_path / "t").mkdir()
    spelled = tmp_path / "t" / "new" / ".." / "k"
    # The off-corpus surface is not created, so its root keeps the spelling it was given.
    facade_module.open_store(
        GIT, spelled, create=True, create_surfaces=False, cache_dir=tmp_path / "cache"
    )
    place = tmp_path / "t" / "k"
    assert place.is_dir() and not (tmp_path / "t" / "new").exists()
    _forget_everything(tmp_path, monkeypatch)
    assert any(".." in Path(root).parts for root in facade_module._FORGOTTEN)

    with acting_as(Caller.system("cli")):
        # Somewhere else entirely: asked of nobody, and not refused.
        assert repo_elsewhere.head() is not None
        assert repo_elsewhere.tracked_paths("wiki") == ["wiki/ada.md"]
        # The store's own place: its checks cannot be repeated, so it is refused.
        there = _handle(place)
        for call in (there.head, there.tracked_paths, lambda: there.tracked_paths("raw")):
            with pytest.raises(storage.local.LocalRefusal, match="restart the process"):
                call()


def test_a_forgotten_root_that_cannot_be_placed_at_all_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reopen_tables: None, repo_elsewhere: Any
) -> None:
    """With no record of where a forgotten root was, one the kernel cannot resolve is
    not provably elsewhere: refused, as before."""
    lost = os.fspath(tmp_path / "gone" / ".." / "k")
    monkeypatch.setitem(facade_module._FORGOTTEN, lost, {-1})
    with acting_as(Caller.system("cli")):
        with pytest.raises(storage.local.LocalRefusal, match="restart the process"):
            repo_elsewhere.head()
        # ... and with a record whose place cannot be resolved either.
        loop = tmp_path / "loop"
        loop.symlink_to(loop)
        monkeypatch.setitem(facade_module._FORGOTTEN_PLACES, lost, {(os.fspath(loop), None)})
        with pytest.raises(storage.local.LocalRefusal, match="restart the process"):
            repo_elsewhere.head()
        # A record that places it somewhere else lifts the refusal.
        elsewhere = (os.fspath(tmp_path / "k"), None)
        monkeypatch.setitem(facade_module._FORGOTTEN_PLACES, lost, {elsewhere})
        assert repo_elsewhere.head() is not None


@pytest.fixture
def repo_elsewhere(tmp_path: Path) -> Repository:
    top = init_repo(tmp_path / "elsewhere")
    write(top / "wiki" / "ada.md", "ada\n")
    commit_all(top, "seed")
    return _handle(top)


class _EqualToAll(RecordingAuthorizer):
    """An authorizer that claims to equal every other one."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = RecordingAuthorizer.__hash__


def _refused_as_forgotten(repo: Repository) -> None:
    with acting_as(Caller.system("cli")):
        for call in (repo.head, repo.tracked_paths, lambda: repo.tracked_paths("raw")):
            with pytest.raises(storage.local.LocalRefusal, match="restart the process"):
                call()


def test_only_an_identical_reopening_reconnects_a_forgotten_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reopen_tables: None
) -> None:
    """As for a directory view (athenaeum#3554): the store opened again with the same
    configuration, root and option objects is the forgotten description, and is asked
    again. Any other opening is a new one and answers for nothing that was forgotten:
    another authorizer, an equal one that is another object, one more option."""
    authorizer = _EqualToAll()
    twin = _EqualToAll()
    assert authorizer == twin and authorizer is not twin
    root, excluded = _knowledge(tmp_path, authorizer=authorizer)
    cache = tmp_path / "cache"
    repo = _handle(root)
    _forget_everything(tmp_path, monkeypatch)
    _refused_as_forgotten(repo)

    for options in (
        {"authorizer": twin},  # equal, not identical
        {"authorizer": RecordingAuthorizer()},
        {},  # the default authorizer
        {"authorizer": authorizer, "namespace_modes": {"pages": 0o640}},
    ):
        held = storage.open_facade(GIT, root, cache_dir=cache, **options)
        _refused_as_forgotten(repo)
        assert held.locations()
        del held
    assert twin.asked == []

    held = storage.open_facade(GIT, root, cache_dir=cache, authorizer=authorizer)
    del held
    gc.collect()  # dropped: the description itself is back, and is reopened
    authorizer.asked.clear()
    with acting_as(Caller.system("cli")):
        assert repo.head() is not None
        assert repo.tracked_paths("raw") == ["raw/a.md"]
    assert {(op, location) for _c, op, location in authorizer.asked} == {
        ("history.read", HOME),
        ("history.read", excluded),
    }


def test_an_identical_reopening_somewhere_else_does_not_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reopen_tables: None
) -> None:
    """A forgotten store that was renamed is refused under its new name; opening an
    identical store where it used to be is another place, and lifts nothing: neither
    for the directory that moved nor for the name it left."""
    authorizer = RecordingAuthorizer()
    cache = tmp_path / "cache"
    real = tmp_path / "a" / "k"
    storage.open_facade(GIT, real, create=True, cache_dir=cache, authorizer=authorizer)
    _forget_everything(tmp_path, monkeypatch)
    moved = tmp_path / "a" / "elsewhere"
    real.rename(moved)
    held = storage.open_facade(GIT, real, create=True, cache_dir=cache, authorizer=authorizer)
    _refused_as_forgotten(_handle(moved))
    _refused_as_forgotten(_handle(real))
    del held
    gc.collect()
    _refused_as_forgotten(_handle(moved))
    _refused_as_forgotten(_handle(real))


def _as_a_later_process() -> None:
    """Drop what this process knows of the stores opened so far, as a new process would."""
    gc.collect()
    for table in (
        facade_module._RETAINED,
        facade_module._DESCRIBED,
        facade_module._DESCRIBED_PLACES,
        facade_module._FORGOTTEN,
        facade_module._FORGOTTEN_PLACES,
        facade_module._FORGOTTEN_DESCRIPTIONS,
    ):
        table.clear()
    gc.collect()


def test_a_forgotten_root_spelled_through_a_symlink_stays_refused_when_the_symlink_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reopen_tables: None
) -> None:
    """``t/link -> e/d``: a store opened as ``t/link/../k`` is at ``e/k``, where the
    kernel resolves it, and not at ``t/k``, the textual collapse. Once it is forgotten
    and ``link`` is removed the spelling resolves nowhere; the place it was at does."""
    real = tmp_path / "e" / "k"
    (tmp_path / "e" / "d").mkdir(parents=True)
    facade_module.open_store(GIT, real, create=True, cache_dir=tmp_path / "cache")
    _as_a_later_process()
    (tmp_path / "t").mkdir()
    link = tmp_path / "t" / "link"
    link.symlink_to(tmp_path / "e" / "d")
    spelled = link / ".." / "k"
    assert os.path.samefile(spelled, real)
    facade_module.open_store(GIT, spelled, cache_dir=tmp_path / "cache")
    _forget_everything(tmp_path, monkeypatch)
    there = _handle(real)
    with acting_as(Caller.system("cli")):
        with pytest.raises(storage.local.LocalRefusal, match="restart the process"):
            there.head()
        link.unlink()
        for call in (there.head, lambda: there.tracked_paths("wiki")):
            with pytest.raises(storage.local.LocalRefusal, match="restart the process"):
                call()


@pytest.mark.parametrize("left_behind", ["nothing", "loop", "directory"])
def test_a_forgotten_root_is_followed_when_its_directory_is_renamed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reopen_tables: None,
    repo_elsewhere: Any,
    left_behind: str,
) -> None:
    """A renamed directory is the same directory. Whatever is left under the old name
    (nothing, a link that resolves nowhere, another directory), the store's new name
    is refused; a link that resolves nowhere leaves the store not provably anywhere."""
    real = tmp_path / "a" / "k"
    facade_module.open_store(GIT, real, create=True, cache_dir=tmp_path / "cache")
    _forget_everything(tmp_path, monkeypatch)
    moved = tmp_path / "a" / "K2"
    real.rename(moved)
    if left_behind == "loop":
        real.symlink_to("k")
    elif left_behind == "directory":
        real.mkdir()
    with acting_as(Caller.system("cli")):
        alias = tmp_path / "a" / "k2"  # the same directory where the volume folds case
        for spelling in [moved] + ([alias] if alias.exists() else []):
            there = _handle(spelling)
            for call in (there.head, lambda there=there: there.tracked_paths("wiki")):
                with pytest.raises(storage.local.LocalRefusal, match="restart the process"):
                    call()
        if left_behind == "loop":
            with pytest.raises(storage.local.LocalRefusal, match="restart the process"):
                repo_elsewhere.head()
        else:
            assert repo_elsewhere.head() is not None
