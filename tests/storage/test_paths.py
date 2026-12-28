# SPDX-License-Identifier: Apache-2.0
"""The path primitive (athenaeum#3505): symlinks, ``..``, case aliases, swaps, removal."""

from __future__ import annotations

import os
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage import paths
from athenaeum.storage.paths import PathRefused
from tests.env_contract import require

DIR = os.O_RDONLY | os.O_DIRECTORY


@contextmanager
def opened(path: Path) -> Iterator[int]:
    fd = os.open(path, DIR)
    try:
        yield fd
    finally:
        os.close(fd)


def case_insensitive(tmp: Path) -> bool:
    probe = tmp / "CaseProbe"
    probe.mkdir()
    try:
        return (tmp / "caseprobe").exists()
    finally:
        probe.rmdir()


def resolve(root: Path, relative: str, **kw: object) -> tuple[str, str]:
    """``(parent directory real path, leaf)`` of resolve_beneath, descriptors closed."""
    with opened(root) as rfd:
        fd, leaf = paths.resolve_beneath(rfd, relative, **kw)  # type: ignore[arg-type]
        try:
            return os.path.realpath(f"/dev/fd/{fd}") if sys.platform == "linux" else _fd_path(
                fd
            ), leaf
        finally:
            os.close(fd)


def _fd_path(fd: int) -> str:
    import fcntl

    return os.path.realpath(fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024).split(b"\0")[0].decode())


# -- malformed names --------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "/abs", "a\x00b", "a//b", "a/", "..", "a/..", "."])
def test_malformed_names_are_refused(tmp_path: Path, bad: str) -> None:
    with opened(tmp_path) as rfd, pytest.raises(PathRefused):
        paths.resolve_beneath(rfd, bad)


def test_a_plain_name_resolves_to_the_root_directory_and_the_leaf(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    parent, leaf = resolve(tmp_path, "a/b.md")
    assert parent == os.path.realpath(tmp_path / "a") and leaf == "b.md"


# -- symlinks ---------------------------------------------------------------------------


def test_a_symlinked_directory_component_is_refused_by_default(tmp_path: Path) -> None:
    root, other = tmp_path / "root", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / "link").symlink_to(other, target_is_directory=True)
    with opened(root) as rfd, pytest.raises(PathRefused, match="symlink"):
        paths.resolve_beneath(rfd, "link/x")


def test_the_final_component_is_never_followed(tmp_path: Path) -> None:
    root, other = tmp_path / "root", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / "leaf").symlink_to(other / "target")
    parent, leaf = resolve(root, "leaf")
    assert parent == os.path.realpath(root) and leaf == "leaf"


def test_a_symlink_to_an_allowed_root_is_followed(tmp_path: Path) -> None:
    root, ext = tmp_path / "root", tmp_path / "ext"
    root.mkdir()
    ext.mkdir()
    (root / "link").symlink_to(ext, target_is_directory=True)
    with opened(root) as rfd, opened(ext) as efd:
        fd, leaf = paths.resolve_beneath(rfd, "link/x.md", external_roots=[efd])
        try:
            assert paths.identity(fd) == paths.identity(efd) and leaf == "x.md"
        finally:
            os.close(fd)


def test_a_symlink_to_any_other_directory_is_refused_even_with_external_roots(
    tmp_path: Path,
) -> None:
    root, ext, other = tmp_path / "root", tmp_path / "ext", tmp_path / "other"
    for d in (root, ext, other):
        d.mkdir()
    (root / "link").symlink_to(other, target_is_directory=True)
    with opened(root) as rfd, opened(ext) as efd, pytest.raises(PathRefused, match="allowed"):
        paths.resolve_beneath(rfd, "link/x", external_roots=[efd])


def test_a_symlink_into_a_directory_inside_an_allowed_root_is_followed(tmp_path: Path) -> None:
    """athenaeum#3517: the link may lead to the external root or to a directory inside it."""
    root, ext = tmp_path / "root", tmp_path / "ext"
    (ext / "scope" / "memory").mkdir(parents=True)
    root.mkdir()
    (tmp_path / "x").write_bytes(b"outside")
    (root / "link").symlink_to(ext / "scope" / "memory", target_is_directory=True)
    with opened(root) as rfd, opened(ext) as efd:
        fd, leaf = paths.resolve_beneath(rfd, "link/m.md", external_roots=[efd])
        try:
            with opened(ext / "scope" / "memory") as target:
                assert paths.identity(fd) == paths.identity(target) and leaf == "m.md"
        finally:
            os.close(fd)
        # ``..`` stops at the directory the link named, even though the root is higher
        with pytest.raises(PathRefused):
            paths.resolve_beneath(rfd, "link/../x", external_roots=[efd])


def test_a_symlink_inside_an_allowed_root_that_points_back_out_is_refused(tmp_path: Path) -> None:
    root, ext, other = tmp_path / "root", tmp_path / "ext", tmp_path / "other"
    for d in (root, ext, other):
        d.mkdir()
    (root / "link").symlink_to(ext, target_is_directory=True)
    (ext / "back").symlink_to(other, target_is_directory=True)
    with opened(root) as rfd, opened(ext) as efd, pytest.raises(PathRefused):
        paths.resolve_beneath(rfd, "link/back/x", external_roots=[efd])


def test_dotdot_cannot_climb_out_of_an_external_root(tmp_path: Path) -> None:
    root, ext = tmp_path / "root", tmp_path / "ext"
    root.mkdir()
    ext.mkdir()
    (root / "link").symlink_to(ext, target_is_directory=True)
    with opened(root) as rfd, opened(ext) as efd, pytest.raises(PathRefused, match="leave"):
        paths.resolve_beneath(rfd, "link/../x", external_roots=[efd])


# -- ``..`` ------------------------------------------------------------------------------


def test_dotdot_pops_the_descriptor_stack_and_stops_at_the_root(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    parent, leaf = resolve(tmp_path, "a/b/../c.md")
    assert parent == os.path.realpath(tmp_path / "a") and leaf == "c.md"
    with opened(tmp_path) as rfd, pytest.raises(PathRefused, match="leave"):
        paths.resolve_beneath(rfd, "a/../../x")


def test_a_symlink_followed_by_dotdot_is_refused_not_collapsed(tmp_path: Path) -> None:
    root, other = tmp_path / "root", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / "link").symlink_to(other, target_is_directory=True)
    with opened(root) as rfd, pytest.raises(PathRefused):
        paths.resolve_beneath(rfd, "link/../k")


# -- creation ---------------------------------------------------------------------------


def test_create_mode_makes_missing_directories_and_reports_each_parent(tmp_path: Path) -> None:
    made: list[int] = []
    with opened(tmp_path) as rfd:
        fd, leaf = paths.resolve_beneath(
            rfd, "a/b/c.md", create_mode=0o700, on_create=lambda parent: made.append(parent)
        )
        os.close(fd)
    assert (tmp_path / "a" / "b").is_dir() and leaf == "c.md" and len(made) == 2
    assert (tmp_path / "a").stat().st_mode & 0o700 == 0o700


def test_a_missing_directory_without_create_mode_is_file_not_found(tmp_path: Path) -> None:
    with opened(tmp_path) as rfd, pytest.raises(FileNotFoundError):
        paths.resolve_beneath(rfd, "nope/x.md")


# -- is_within --------------------------------------------------------------------------


def test_is_within_judges_by_identity(tmp_path: Path) -> None:
    root, other = tmp_path / "root", tmp_path / "other"
    (root / "sub").mkdir(parents=True)
    other.mkdir()
    (root / "alias").symlink_to(root / "sub", target_is_directory=True)
    (root / "out").symlink_to(other, target_is_directory=True)
    with opened(root) as rfd:
        assert paths.is_within(root, rfd)
        assert paths.is_within(root / "sub" / "new.md", rfd)
        assert paths.is_within(root / "alias" / "new.md", rfd)
        assert paths.is_within(root / "never" / "made" / "x", rfd)
        assert not paths.is_within(other / "x", rfd)
        assert not paths.is_within(root / "out" / "x", rfd)
        assert not paths.is_within(root / "out", rfd)
        with opened(root / "sub") as sfd:
            assert paths.is_within(sfd, rfd)
        with opened(other) as ofd:
            assert not paths.is_within(ofd, rfd)


def test_a_symlinked_leaf_is_judged_by_its_target(tmp_path: Path) -> None:
    root, other = tmp_path / "root", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (other / "f").write_text("x")
    (root / "real").write_text("x")
    (root / "in").symlink_to(root / "real")
    (root / "out").symlink_to(other / "f")
    with opened(root) as rfd:
        assert paths.is_within(root / "in", rfd)
        assert not paths.is_within(root / "out", rfd)


def test_symlink_plus_dotdot_gets_the_verdict_of_the_file_a_write_would_create(
    tmp_path: Path,
) -> None:
    """Bug 2 (Quine): the kernel goes through the link first; the check must agree."""
    store, outside = tmp_path / "store", tmp_path / "outside"
    (store / "sub").mkdir(parents=True)
    (outside / "dir").mkdir(parents=True)
    (store / "link").symlink_to(outside / "dir", target_is_directory=True)
    spelled = store / "link" / ".." / "k"
    with opened(store) as sfd:
        verdict = paths.is_within(spelled, sfd)
    fd = os.open(spelled.parent, DIR)  # the directory a write to it would use
    os.close(fd)
    (spelled).write_text("w")  # what a writer that hands the string to the kernel creates
    created_inside = (store / "k").exists()
    assert verdict is (created_inside is True)
    assert not verdict and (outside / "k").exists()


def test_a_case_alias_of_the_root_is_inside(tmp_path: Path) -> None:
    require("case_folding_volume")
    root = tmp_path / "knowledge"
    root.mkdir()
    with opened(root) as rfd:
        assert paths.is_within(tmp_path / "KNOWLEDGE" / "k", rfd)
        assert paths.is_within(tmp_path / "Knowledge", rfd)


def test_is_within_path_handles_a_root_that_does_not_exist_yet(tmp_path: Path) -> None:
    store = tmp_path / "later" / "store"
    assert paths.is_within_path(store / "a" / "b", store)
    assert paths.is_within_path(store, store)
    assert not paths.is_within_path(tmp_path / "later" / "other", store)
    assert not paths.is_within_path(tmp_path / "x", store)
    store.mkdir(parents=True)
    assert paths.is_within_path(store / "a", store)
    assert not paths.is_within_path(tmp_path / "later" / "other", store)


def test_is_within_path_absent_root_compares_the_existing_ancestor_by_identity(
    tmp_path: Path,
) -> None:
    """The same trailing names under a different existing directory are outside.

    The root ``a/later/store`` does not exist; its deepest existing ancestor is ``a``. A path
    ``b/later/store/k`` has the same not-yet-existing names below a *different* existing
    directory ``b``. Only the identity comparison of the two existing ancestors tells them apart
    (athenaeum#3513 item 8: dropping it from the absent-root branch must fail this test).
    """
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    store = tmp_path / "a" / "later" / "store"
    assert paths.is_within_path(tmp_path / "a" / "later" / "store" / "k", store)
    assert not paths.is_within_path(tmp_path / "b" / "later" / "store" / "k", store)
    assert not paths.is_within_path(tmp_path / "b" / "later" / "store", store)


# -- on-disk spelling -------------------------------------------------------------------


def test_an_existing_leaf_is_returned_as_the_name_the_directory_stores(tmp_path: Path) -> None:
    require("case_folding_volume")
    (tmp_path / "Ada.md").write_text("x")
    _, leaf = resolve(tmp_path, "ada.md")
    assert leaf == "Ada.md"
    _, leaf = resolve(tmp_path, "ADA.MD")
    assert leaf == "Ada.md"
    _, fresh = resolve(tmp_path, "New.md")
    assert fresh == "New.md"


def test_a_case_variant_on_a_case_sensitive_volume_is_a_different_name(tmp_path: Path) -> None:
    if case_insensitive(tmp_path):
        pytest.skip("case-insensitive filesystem")
    (tmp_path / "Ada.md").write_text("x")
    _, leaf = resolve(tmp_path, "ada.md")
    assert leaf == "ada.md"


def test_a_unicode_normalisation_variant_resolves_to_the_stored_spelling(tmp_path: Path) -> None:
    require("normalisation_folding_volume")
    nfc = unicodedata.normalize("NFC", "éa.md")
    nfd = unicodedata.normalize("NFD", "éa.md")
    (tmp_path / nfc).write_text("x")
    _, leaf = resolve(tmp_path, nfd)
    assert os.listdir(tmp_path) == [leaf]


# -- swapped components -----------------------------------------------------------------


def test_a_directory_swapped_for_a_symlink_after_the_walk_does_not_redirect_the_use(
    tmp_path: Path,
) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    (root / "d").mkdir(parents=True)
    outside.mkdir()
    with opened(root) as rfd:
        fd, leaf = paths.resolve_beneath(rfd, "d/x.md")
        try:
            (root / "d").rename(root / "moved")
            (root / "d").symlink_to(outside, target_is_directory=True)
            out = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
            os.close(out)
        finally:
            os.close(fd)
    assert (root / "moved" / "x.md").exists()
    assert list(outside.iterdir()) == []


def test_a_swap_between_components_is_refused_not_followed(tmp_path: Path) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    (root / "d").mkdir(parents=True)
    outside.mkdir()
    (root / "d").rmdir()
    (root / "d").symlink_to(outside, target_is_directory=True)
    with opened(root) as rfd, pytest.raises(PathRefused):
        paths.resolve_beneath(rfd, "d/x.md", create_mode=0o700)
    assert list(outside.iterdir()) == []


# -- physical_normalize -----------------------------------------------------------------


def test_physical_normalize_collapses_dotdot_only_when_the_kernel_agrees(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "shared").mkdir()
    assert paths.physical_normalize(tmp_path / "a" / ".." / "shared" / "f") == str(
        tmp_path / "shared" / "f"
    )
    assert paths.physical_normalize(tmp_path / "a" / "f") == str(tmp_path / "a" / "f")
    other = tmp_path / "other"
    (other / "deep").mkdir(parents=True)
    (tmp_path / "a" / "link").symlink_to(other / "deep", target_is_directory=True)
    with pytest.raises(PathRefused):
        paths.physical_normalize(tmp_path / "a" / "link" / ".." / "k")


# -- removal ----------------------------------------------------------------------------


def test_remove_empty_dirs_under_removes_the_chain_deepest_first_and_stops_at_content(
    tmp_path: Path,
) -> None:
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "a" / "keep.txt").write_text("x")
    with opened(tmp_path) as rfd:
        assert paths.remove_empty_dirs_under(rfd, ["a", "b", "c"]) == ["c", "b"]
    assert (tmp_path / "a" / "keep.txt").exists() and not (tmp_path / "a" / "b").exists()


def test_remove_empty_dirs_under_tolerates_missing_components(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    with opened(tmp_path) as rfd:
        assert paths.remove_empty_dirs_under(rfd, ["a", "gone", "c"]) == ["a"]
    assert not (tmp_path / "a").exists()


def test_remove_empty_dirs_under_refuses_a_swapped_ancestor_and_touches_nothing_behind_it(
    tmp_path: Path,
) -> None:
    """Quine's finding on init rollback: an ancestor swapped for a symlink after the open."""
    root, target = tmp_path / "root", tmp_path / "target"
    (root / "a").mkdir(parents=True)
    (target / "b" / "c").mkdir(parents=True)
    (root / "a").rmdir()
    (root / "a").symlink_to(target, target_is_directory=True)
    with opened(root) as rfd, pytest.raises(PathRefused):
        paths.remove_empty_dirs_under(rfd, ["a", "b", "c"])
    assert (target / "b" / "c").is_dir()


def test_remove_empty_dirs_under_never_follows_a_symlink_among_created_components(
    tmp_path: Path,
) -> None:
    root, target = tmp_path / "root", tmp_path / "target"
    (root / "a").mkdir(parents=True)
    (target / "c").mkdir(parents=True)
    (root / "a" / "b").symlink_to(target, target_is_directory=True)
    with opened(root) as rfd, pytest.raises(PathRefused):
        paths.remove_empty_dirs_under(rfd, ["a", "b", "c"])
    assert (target / "c").is_dir() and (root / "a").is_dir()


# -- descriptors ------------------------------------------------------------------------


def _open_descriptors() -> set[tuple[int, int, int]]:
    """Every open descriptor with the object it is open on: ``(number, st_dev, st_ino)``."""
    found = set()
    for name in os.listdir("/dev/fd"):
        try:
            st = os.fstat(int(name))
        except OSError:  # the one the listing itself used
            continue
        found.add((int(name), st.st_dev, st.st_ino))
    return found


@contextmanager
def no_new_descriptor() -> Iterator[None]:
    """Fail if a descriptor opened in the block is still open after it.

    Not a count: a file an earlier test left behind may be closed by the garbage
    collector at any moment, which changes the number and would also hide a leak. A new
    descriptor that takes over a freed number is still seen, as it is open on another
    object.
    """
    before = _open_descriptors()
    yield
    left = _open_descriptors() - before
    assert not left, f"left open (number, device, inode): {sorted(left)}"


def test_the_descriptor_check_sees_a_leak_and_ignores_what_others_close(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    others = [os.open(tmp_path, DIR) for _ in range(3)]
    with no_new_descriptor():
        for fd in others[:2]:
            os.close(fd)
    leaked = -1
    with pytest.raises(AssertionError, match="left open"), no_new_descriptor():
        os.close(others[2])
        leaked = os.open(tmp_path / "a", DIR)  # takes the freed number: the count is equal
    os.close(leaked)


def test_the_primitive_leaks_no_descriptors(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "x").symlink_to(tmp_path / "a", target_is_directory=True)
    with opened(tmp_path) as rfd:
        with no_new_descriptor():
            for rel in ("a/b/f", "a/../a/f", "f"):
                os.close(paths.resolve_beneath(rfd, rel)[0])
            for bad in ("x/f", "../f", "a//f"):
                with pytest.raises(PathRefused):
                    paths.resolve_beneath(rfd, bad)
            with pytest.raises(FileNotFoundError):
                paths.resolve_beneath(rfd, "nope/f")
            paths.is_within(tmp_path / "a" / "f", rfd)
            os.close(paths.open_dir_beneath(rfd, "a/b"))


def test_last_only_removes_just_the_final_directory(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    with opened(tmp_path) as rfd:
        assert paths.remove_empty_dirs_under(rfd, ["a", "b"], last_only=True) == ["b"]
    assert (tmp_path / "a").is_dir() and not (tmp_path / "a" / "b").exists()


def test_last_only_reports_what_rmdir_reported(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "f").write_text("x")
    (tmp_path / "a" / "c").symlink_to(tmp_path / "a" / "b", target_is_directory=True)
    with opened(tmp_path) as rfd:
        with pytest.raises(OSError) as full:
            paths.remove_empty_dirs_under(rfd, ["a", "b"], last_only=True)
        assert full.value.errno in (66, 39)  # ENOTEMPTY on macOS, Linux
        with pytest.raises(NotADirectoryError):  # rmdir never follows a final symlink
            paths.remove_empty_dirs_under(rfd, ["a", "c"], last_only=True)
        assert paths.remove_empty_dirs_under(rfd, ["gone", "x"], last_only=True) == []
        assert paths.remove_empty_dirs_under(rfd, ["a", "gone"], last_only=True) == []
    assert (tmp_path / "a" / "b" / "f").exists()


# -- a root that does not exist yet (athenaeum#3505 review, B2) -------------------------


def test_a_case_alias_of_a_root_that_does_not_exist_yet_is_inside(tmp_path: Path) -> None:
    """Quine's probe: ``x/KNOWLEDGE/k`` under the absent root ``x/knowledge`` was outside."""
    require("case_folding_volume")
    store = tmp_path / "knowledge"
    assert paths.is_within_path(tmp_path / "KNOWLEDGE" / "k", store)
    assert paths.is_within_path(tmp_path / "Knowledge", store)
    assert paths.is_within_path(tmp_path / "KNOWLEDGE" / "Logs" / "k.jsonl", store)
    assert not paths.is_within_path(tmp_path / "KNOWLEDGE2" / "k", store)
    assert not paths.is_within_path(tmp_path / "KNOWLEDG", store)
    assert not store.exists() and list(tmp_path.iterdir()) == []


def test_a_case_alias_below_the_nearest_existing_ancestor_is_inside(tmp_path: Path) -> None:
    """Quine's probe: ``/x/STORE/SUB/k`` under ``/x/store/sub`` with only ``sub`` absent."""
    require("case_folding_volume")
    (tmp_path / "store").mkdir()
    root = tmp_path / "store" / "sub"
    assert paths.is_within_path(tmp_path / "STORE" / "SUB" / "k", root)
    assert paths.is_within_path(tmp_path / "store" / "Sub", root)
    assert not paths.is_within_path(tmp_path / "STORE" / "other" / "k", root)
    assert not paths.is_within_path(tmp_path / "STORE", root)


def test_a_normalisation_variant_of_a_root_that_does_not_exist_yet_is_inside(
    tmp_path: Path,
) -> None:
    """Quine's probe: the decomposed spelling of an absent composed root was outside."""
    require("normalisation_folding_volume")
    nfc = unicodedata.normalize("NFC", "café")
    nfd = unicodedata.normalize("NFD", "café")
    assert nfc != nfd
    assert paths.is_within_path(tmp_path / nfd / "k", tmp_path / nfc)
    assert paths.is_within_path(tmp_path / nfc / "k", tmp_path / nfd)
    assert not paths.is_within_path(tmp_path / "cafe" / "k", tmp_path / nfc)


def test_names_that_differ_by_case_stay_distinct_where_the_volume_distinguishes_them(
    tmp_path: Path,
) -> None:
    if case_insensitive(tmp_path):
        pytest.skip("case-insensitive filesystem")
    store = tmp_path / "knowledge"
    assert not paths.is_within_path(tmp_path / "KNOWLEDGE" / "k", store)
    assert paths.is_within_path(tmp_path / "knowledge" / "k", store)
    (tmp_path / "store").mkdir()
    assert not paths.is_within_path(tmp_path / "STORE" / "SUB" / "k", tmp_path / "store" / "sub")


def test_the_volume_is_asked_how_it_matches_names(tmp_path: Path) -> None:
    """The fold decision agrees with what the volume does to a real pair of names."""
    (tmp_path / "Cased").mkdir()
    with opened(tmp_path) as fd:
        assert paths._folds_case(fd) is (tmp_path / "cASED").exists()
    with opened(tmp_path / "Cased") as fd:  # empty: asked of the volume, or of its own name
        assert paths._folds_case(fd) is (tmp_path / "cASED").exists()


def test_a_root_that_is_a_file_holds_only_itself(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("x")
    assert paths.is_within_path(tmp_path / "file", tmp_path / "file")
    assert not paths.is_within_path(tmp_path / "other", tmp_path / "file")
    assert not paths.is_within_path(tmp_path, tmp_path / "file")


@pytest.mark.parametrize("root_exists", [True, False])
def test_an_unresolvable_path_is_refused_whether_or_not_the_root_exists(
    tmp_path: Path, root_exists: bool
) -> None:
    """It used to be an exception under an existing root and ``False`` under an absent one."""
    root = tmp_path / "store"
    if root_exists:
        root.mkdir()
    (tmp_path / "loopa").symlink_to("loopb")
    (tmp_path / "loopb").symlink_to("loopa")
    with pytest.raises(PathRefused):
        paths.is_within_path(tmp_path / "loopa" / "k", root)
    with pytest.raises(PathRefused):
        paths.is_within_path(tmp_path / "nope" / ".." / "k", root)


def test_a_refused_containment_question_leaks_no_descriptor(tmp_path: Path) -> None:
    """The root's descriptor was left open when the path could not be resolved."""
    with no_new_descriptor():
        for _ in range(20):
            with pytest.raises(PathRefused):
                paths.is_within_path(tmp_path / "nope" / ".." / "k", tmp_path / "absent-root")
            paths.is_within_path(tmp_path / "a" / "k", tmp_path / "absent-root")


def test_a_refused_normalisation_leaks_no_descriptor(tmp_path: Path) -> None:
    """The original parent's descriptor was left open when the collapsed parent was missing:
    the refused symlink-plus-``..`` case."""
    (tmp_path / "b" / "c").mkdir(parents=True)
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "link").symlink_to(tmp_path / "b" / "c", target_is_directory=True)
    (tmp_path / "b" / "xx").mkdir()  # exists through the link, not through the collapse
    with no_new_descriptor():
        for _ in range(20):
            with pytest.raises(PathRefused):
                paths.physical_normalize(tmp_path / "a" / "link" / ".." / "xx" / "f")
            with pytest.raises(PathRefused):
                paths.physical_normalize(tmp_path / "missing" / ".." / "f")


def test_a_dotdot_path_whose_parent_is_yet_to_be_made_is_refused(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    with pytest.raises(PathRefused, match="cannot be resolved"):
        paths.physical_normalize(tmp_path / "a" / ".." / "later" / "f")
    assert paths.physical_normalize(tmp_path / "a" / ".." / "f") == str(tmp_path / "f")


@pytest.mark.skipif(os.geteuid() == 0, reason="root passes every permission check")
def test_an_ancestor_that_can_be_searched_but_not_read_is_no_obstacle(tmp_path: Path) -> None:
    """``..`` was opened for reading, so an ``--x`` ancestor raised ``PermissionError``."""
    locked = tmp_path / "a711"
    (locked / "b" / "cache").mkdir(parents=True)
    store = tmp_path / "store"
    store.mkdir()
    locked.chmod(0o111)
    try:
        assert not paths.is_within_path(locked / "b" / "cache" / "f", store)
        assert paths.is_within_path(locked / "b" / "cache" / "f", locked / "b")
        assert not paths.is_within_path(locked / "b" / "new" / "f", tmp_path / "later")
        with opened(store) as sfd:
            assert not paths.is_within(locked / "b" / "cache", sfd)
    finally:
        locked.chmod(0o755)


# -- the stored spelling: cost and races (B3, B4) ---------------------------------------


def test_an_entry_that_vanishes_while_its_spelling_is_looked_up_is_just_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read racing a delete was a ``PathRefused`` (an escape) instead of a missing file."""
    require("case_folding_volume")
    (tmp_path / "Ada.md").write_text("x")
    real_listdir = os.listdir

    def vanish_then_list(where: object) -> list[str]:
        (tmp_path / "Ada.md").unlink(missing_ok=True)
        return real_listdir(where)  # type: ignore[arg-type]

    monkeypatch.setattr(paths, "_kernel_spelling", lambda *a: None)  # force the listing path
    monkeypatch.setattr(os, "listdir", vanish_then_list)
    _, leaf = resolve(tmp_path, "ada.md")
    assert leaf == "ada.md"


def test_a_stale_lstat_is_not_an_escape(tmp_path: Path) -> None:
    (tmp_path / "Ada.md").write_text("x")
    with opened(tmp_path) as fd:
        st = os.stat("Ada.md", dir_fd=fd, follow_symlinks=False)
        (tmp_path / "Ada.md").unlink()
        assert paths._stored_name(fd, "ada.md", st) == "ada.md"


def test_the_spelling_lookup_can_be_skipped(tmp_path: Path) -> None:
    require("case_folding_volume")
    (tmp_path / "Ada.md").write_text("x")
    assert resolve(tmp_path, "ada.md", stored_name=False)[1] == "ada.md"
    assert resolve(tmp_path, "ada.md")[1] == "Ada.md"


@pytest.mark.skipif(sys.platform != "darwin", reason="F_GETPATH is macOS")
def test_the_stored_spelling_is_read_from_the_entry_not_by_listing_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    require("case_folding_volume")
    nfc = unicodedata.normalize("NFC", "Zoë.md")
    for name in ("Ada.md", nfc):
        (tmp_path / name).write_text("x")
    (tmp_path / "Link.md").symlink_to("nowhere")

    def no_listing(*_: object) -> list[str]:
        raise AssertionError("the directory was listed to find one name")

    monkeypatch.setattr(os, "listdir", no_listing)
    assert resolve(tmp_path, "ADA.MD")[1] == "Ada.md"
    assert resolve(tmp_path, unicodedata.normalize("NFD", "zoë.md"))[1] == nfc
    assert resolve(tmp_path, "link.md")[1] == "Link.md"


def test_a_hard_link_under_another_name_does_not_mislead_the_spelling(tmp_path: Path) -> None:
    """The kernel may report a file under another of its links; that answer is not used."""
    require("case_folding_volume")
    (tmp_path / "Ada.md").write_text("x")
    os.link(tmp_path / "Ada.md", tmp_path / "other.md")
    assert resolve(tmp_path, "ada.md")[1] == "Ada.md"
    assert resolve(tmp_path, "OTHER.md")[1] == "other.md"


@pytest.mark.skipif(sys.platform != "darwin", reason="F_GETPATH is macOS")
def test_a_kernel_answer_naming_another_hard_link_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forced: the kernel reports the file under its other link. That path is the same
    object, so only the name comparison keeps it from being returned as the spelling."""
    require("case_folding_volume")
    (tmp_path / "Ada.md").write_text("x")
    os.link(tmp_path / "Ada.md", tmp_path / "other.md")
    other = os.fsencode(tmp_path / "other.md") + b"\0"
    monkeypatch.setattr(paths.fcntl, "fcntl", lambda fd, op, arg=0: other)
    assert resolve(tmp_path, "ada.md")[1] == "Ada.md"


# -- make_dir ---------------------------------------------------------------------------


def test_make_dir_serialises_threads_and_lets_the_loser_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two threads never run ``mkdir`` on the same name at once, and each one that did not
    make the directory waits once for it to settle."""
    import threading
    import time

    real_mkdir = os.mkdir
    state = {"inside": 0, "most": 0}
    waits: list[float] = []
    guard = threading.Lock()

    def slow_mkdir(*args: object, **kw: object) -> None:
        with guard:
            state["inside"] += 1
            state["most"] = max(state["most"], state["inside"])
        try:
            time.sleep(0.02)
            real_mkdir(*args, **kw)  # type: ignore[arg-type]
        finally:
            with guard:
                state["inside"] -= 1

    real_sleep = time.sleep

    def recording_sleep(seconds: float) -> None:
        if seconds == paths._MKDIR_SETTLE_SECONDS:
            waits.append(seconds)
        real_sleep(seconds)

    monkeypatch.setattr(os, "mkdir", slow_mkdir)
    monkeypatch.setattr(paths.time, "sleep", recording_sleep)
    results: list[bool] = []
    with opened(tmp_path) as fd:
        threads = [
            threading.Thread(target=lambda: results.append(paths.make_dir("d", 0o700, fd)))
            for _ in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert state["most"] == 1, "two threads were inside mkdir at once"
    assert sorted(results) == [False] * 5 + [True]
    assert len(waits) == 5, "each loser waits once for the winner's directory to settle"


# -- open_at ----------------------------------------------------------------------------


def test_open_at_retries_a_create_that_reports_a_missing_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS can report ENOENT for a racing ``openat(O_CREAT)``. A create is retried a
    bounded number of times; an open that creates nothing is not retried at all."""
    real_open = os.open
    calls = {"n": 0, "fail": 2}

    def flaky_open(name: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None):
        if name == "f":
            calls["n"] += 1
            if calls["n"] <= calls["fail"]:
                raise FileNotFoundError(2, "spurious", "f")
        return real_open(name, flags, mode, dir_fd=dir_fd)  # type: ignore[arg-type]

    with opened(tmp_path) as fd:
        monkeypatch.setattr(os, "open", flaky_open)
        os.close(paths.open_at("f", os.O_WRONLY | os.O_CREAT, 0o600, fd))
        assert calls["n"] == 3 and (tmp_path / "f").exists()
        calls.update(n=0, fail=1)
        with pytest.raises(FileNotFoundError):
            paths.open_at("f", os.O_RDONLY, 0, fd)
        assert calls["n"] == 1, "an open without O_CREAT is not retried"
        calls.update(n=0, fail=10_000)
        with pytest.raises(FileNotFoundError):
            paths.open_at("f", os.O_WRONLY | os.O_CREAT, 0o600, fd)
        assert 1 < calls["n"] <= 50, "the retry is bounded"


# -- names_within (athenaeum#3517) ------------------------------------------------------


def test_names_within_finds_each_root_by_identity_whatever_the_spelling(tmp_path: Path) -> None:
    root = tmp_path / "k"
    (root / "wiki" / "people").mkdir(parents=True)
    (root / "wiki" / "people" / "a.md").write_bytes(b"a")
    (tmp_path / "alias").symlink_to(root, target_is_directory=True)
    file = root / "wiki" / "people" / "a.md"
    roots = [root, root / "wiki", tmp_path / "other", root / "excluded"]
    assert paths.names_within(file, roots) == [
        ["wiki", "people", "a.md"],
        ["people", "a.md"],
        None,
        None,
    ]
    assert paths.names_within(root, [root, tmp_path]) == [[], ["k"]]
    # through a symlink to the root: the same directories, found by identity
    through = tmp_path / "alias" / "wiki" / "people" / "new.md"
    assert paths.names_within(through, [root, root / "wiki"]) == [
        ["wiki", "people", "new.md"],
        ["people", "new.md"],
    ]
    # a symlinked leaf is followed to where it leads
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "link.md").symlink_to(file)
    assert paths.names_within(tmp_path / "other" / "link.md", [root, tmp_path / "other"]) == [
        ["wiki", "people", "a.md"],
        None,
    ]
    if (tmp_path / "K").exists():  # a case-folding volume: an alias is the same root
        assert paths.names_within(tmp_path / "K" / "WIKI" / "x.md", [root / "wiki"]) == [["x.md"]]


def test_names_within_looks_at_a_repeated_root_once_and_answers_for_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One live store is often named three times, and this runs on every page read."""
    root = tmp_path / "k"
    (root / "wiki").mkdir(parents=True)
    walked: list[object] = []
    real = paths._names_down

    def counted(*args: Any) -> list[str]:
        walked.append(args[-1])
        return real(*args)

    monkeypatch.setattr(paths, "_names_down", counted)
    roots = [root, tmp_path / "other", str(root), root / "wiki", root, tmp_path / "other"]
    found = paths.names_within(root / "wiki" / "a.md", roots)
    assert found == [["wiki", "a.md"], None, ["wiki", "a.md"], ["a.md"], ["wiki", "a.md"], None]
    assert len(walked) == 2
    # Each answer is its own list, and nothing is remembered for the next call.
    assert found[0] is not None and found[0] is not found[2]
    (root / "wiki").rename(tmp_path / "other")
    assert paths.names_within(tmp_path / "other" / "a.md", roots)[:2] == [None, ["a.md"]]


def test_names_within_a_root_that_does_not_exist_yet(tmp_path: Path) -> None:
    planned = tmp_path / "k" / "vault"
    assert paths.names_within(planned / "c" / "x.md", [planned, tmp_path / "k", tmp_path]) == [
        ["c", "x.md"],
        ["vault", "c", "x.md"],
        ["k", "vault", "c", "x.md"],
    ]
    assert paths.names_within(planned, [planned]) == [[]]
    assert paths.names_within(tmp_path / "k" / "wiki" / "x.md", [planned]) == [None]
    assert paths.names_within(tmp_path / "x.md", [planned]) == [None]
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    with pytest.raises(PathRefused):
        paths.names_within(loop / "x", [tmp_path])
