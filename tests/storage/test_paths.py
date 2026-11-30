# SPDX-License-Identifier: Apache-2.0
"""The path primitive (athenaeum#3505): symlinks, ``..``, case aliases, swaps, removal."""

from __future__ import annotations

import os
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from athenaeum.storage import paths
from athenaeum.storage.paths import PathRefused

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


def normalization_insensitive(tmp: Path) -> bool:
    nfc = unicodedata.normalize("NFC", "éx")
    nfd = unicodedata.normalize("NFD", "éx")
    (tmp / nfc).write_text("x")
    try:
        return (tmp / nfd).exists()
    finally:
        (tmp / nfc).unlink()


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


@pytest.mark.skipif(sys.platform == "linux", reason="needs a case-insensitive volume")
def test_a_case_alias_of_the_root_is_inside(tmp_path: Path) -> None:
    if not case_insensitive(tmp_path):
        pytest.skip("case-sensitive filesystem")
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


# -- on-disk spelling -------------------------------------------------------------------


def test_an_existing_leaf_is_returned_as_the_name_the_directory_stores(tmp_path: Path) -> None:
    if not case_insensitive(tmp_path):
        pytest.skip("case-sensitive filesystem")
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
    if not normalization_insensitive(tmp_path):
        pytest.skip("filesystem distinguishes normalisation forms")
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


def _open_fds() -> int:
    return len(os.listdir("/dev/fd"))


def test_the_primitive_leaks_no_descriptors(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "x").symlink_to(tmp_path / "a", target_is_directory=True)
    with opened(tmp_path) as rfd:
        before = _open_fds()
        for rel in ("a/b/f", "a/../a/f", "f"):
            os.close(paths.resolve_beneath(rfd, rel)[0])
        for bad in ("x/f", "../f", "a//f"):
            with pytest.raises(PathRefused):
                paths.resolve_beneath(rfd, bad)
        with pytest.raises(FileNotFoundError):
            paths.resolve_beneath(rfd, "nope/f")
        paths.is_within(tmp_path / "a" / "f", rfd)
        os.close(paths.open_dir_beneath(rfd, "a/b"))
        assert _open_fds() == before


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
