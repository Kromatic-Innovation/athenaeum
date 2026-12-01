# SPDX-License-Identifier: Apache-2.0
"""``local._anchor`` and ``local._ensure_dir`` decide by file identity (athenaeum#3513).

They compared ``Path.is_relative_to`` / ``root in here.parents`` spellings, so a symlinked or
case-aliased spelling of the cache root was "outside" it.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from athenaeum.storage import local
from tests.env_contract import require


@pytest.fixture
def real_cache(tmp_path: Path) -> Path:
    cache = tmp_path / "cache"
    cache.mkdir()
    return cache


def _overridable() -> local.Kind:
    return next(k for k in local._KINDS.values() if k.overridable)


def test_an_override_under_a_symlinked_spelling_of_the_cache_anchors_at_the_cache(
    tmp_path: Path, real_cache: Path
) -> None:
    """Kills: ``is_relative_to`` on spellings; the symlink spelling fell out of the cache."""
    alias = tmp_path / "alias"
    alias.symlink_to(real_cache)
    path = alias / "sub" / "k.json"
    assert local._anchor(_overridable(), path, real_cache) == real_cache


def test_an_override_outside_the_cache_anchors_at_its_own_parent(
    tmp_path: Path, real_cache: Path
) -> None:
    path = tmp_path / "elsewhere" / "k.json"
    assert local._anchor(_overridable(), path, real_cache) == path.parent


def test_an_unresolvable_override_anchors_at_its_own_parent(
    tmp_path: Path, real_cache: Path
) -> None:
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    path = tmp_path / "a" / "k.json"
    assert local._anchor(_overridable(), path, real_cache) == path.parent


def test_an_override_under_an_unsearchable_directory_anchors_at_its_own_parent(
    tmp_path: Path, real_cache: Path
) -> None:
    """A path the identity check cannot examine (``PermissionError`` on an ancestor) takes
    the narrower anchor instead of raising out of ``_anchor``."""
    locked = tmp_path / "locked"
    (locked / "inner").mkdir(parents=True)
    path = locked / "inner" / "k.json"
    os.chmod(locked, 0)
    try:
        if os.access(locked / "inner", os.F_OK):
            pytest.skip("running with privileges that ignore directory permissions")
        assert local._anchor(_overridable(), path, real_cache) == path.parent
    finally:
        os.chmod(locked, stat.S_IRWXU)


def test_a_case_alias_of_the_cache_anchors_at_the_cache(tmp_path: Path, real_cache: Path) -> None:
    require("case_folding_volume")
    path = tmp_path / "CACHE" / "k.json"
    assert local._anchor(_overridable(), path, real_cache) == real_cache


def test_ensure_dir_through_a_symlinked_root_makes_private_levels_and_spares_the_root(
    tmp_path: Path,
) -> None:
    """Kills: the string walk found no levels below a symlinked spelling of the root."""
    real = tmp_path / "real"
    real.mkdir(mode=0o755)
    os.chmod(real, 0o755)
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    local._ensure_dir(alias / "a" / "b", private=True, root=real)
    for level in (real / "a", real / "a" / "b"):
        assert stat.S_IMODE(level.stat().st_mode) == 0o700
    assert stat.S_IMODE(real.stat().st_mode) == 0o755


def test_ensure_dir_never_tightens_the_root_reached_by_another_spelling(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    os.chmod(real, 0o755)
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    local._ensure_dir(alias / "a", private=True, root=real)
    assert stat.S_IMODE(real.stat().st_mode) == 0o755
