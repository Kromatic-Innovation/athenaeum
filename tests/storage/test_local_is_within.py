"""``local.is_within``: identity-based containment for callers outside ``storage``."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.storage import local


def _case_insensitive(tmp: Path) -> bool:
    probe = tmp / "CaseProbe"
    probe.mkdir()
    try:
        return (tmp / "caseprobe").exists()
    finally:
        probe.rmdir()


def test_inside_root_and_root_itself(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    assert local.is_within(root, root)
    assert local.is_within(root / "a", root)
    assert local.is_within(str(root / "a" / "file.md"), str(root))  # not yet created
    assert not local.is_within(tmp_path / "other", root)
    assert not local.is_within(tmp_path, root)


def test_sibling_with_shared_name_prefix_is_outside(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    (tmp_path / "store-2").mkdir()
    assert not local.is_within(tmp_path / "store-2" / "k", root)


def test_dotdot_cannot_escape_or_fake_containment(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    (tmp_path / "out").mkdir()
    assert not local.is_within(root / "a" / ".." / ".." / "out" / "k", root)
    assert local.is_within(tmp_path / "out" / ".." / "root" / "a", root)


def test_symlink_out_of_root_is_outside_and_into_root_is_inside(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "escape").symlink_to(outside)
    (outside / "entry").symlink_to(root)
    assert not local.is_within(root / "escape" / "k", root)
    assert local.is_within(outside / "entry" / "k", root)


def test_a_root_that_is_itself_a_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert local.is_within(real / "x", link)
    assert local.is_within(link / "x", real)


def test_root_not_yet_created(tmp_path: Path) -> None:
    root = tmp_path / "later" / "store"
    assert local.is_within(root / "a", root)
    assert not local.is_within(tmp_path / "later" / "other", root)


def test_case_alias_is_the_same_directory_on_a_case_insensitive_volume(tmp_path: Path) -> None:
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive volume")
    root = tmp_path / "knowledge"
    root.mkdir()
    assert local.is_within(tmp_path / "KNOWLEDGE" / "k", root)
    assert local.is_within(root / "k", tmp_path / "Knowledge")


def test_unresolvable_path_raises_a_refusal_rather_than_guessing(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    with pytest.raises(local.LocalRefusal):
        local.is_within(loop / "k", root)
