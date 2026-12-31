# SPDX-License-Identifier: Apache-2.0
"""A private folder is private however it is reached (athenaeum#4535)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from tests.env_contract import require


def _config() -> dict[str, Any]:
    def adapter(root: str, *, private: bool) -> dict[str, Any]:
        on = not private
        return {
            "backing_store": "markdown",
            "surface_root": root,
            "sensitive": private,
            "corpus_policy": {"embedded": on, "recallable": on, "merge_eligible": on},
        }

    return {
        "storage": {
            "adapters": {
                "shelf": adapter("shelf", private=False),
                "inner": adapter("wiki/kept", private=True),
                "deep": adapter("shelf/kept", private=True),
            }
        }
    }


def _read(root: Path, folder: Path) -> bool:
    config = _config()
    return storage.in_the_pages_that_are_read(storage.facade_for(root, config), config, folder)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "wiki").mkdir()
    return tmp_path


@pytest.mark.parametrize("made", [False, True])
def test_the_settings_answer_whether_the_folders_are_there_or_not(root: Path, made: bool) -> None:
    if made:
        for name in ("wiki/kept", "shelf/kept"):
            (root / name).mkdir(parents=True)
    assert _read(root, root / "wiki")
    assert _read(root, root / "shelf" / "page")
    assert not _read(root, root / "wiki" / "kept" / "page")
    assert not _read(root, root / "shelf" / "kept")
    assert not _read(root, root / "elsewhere")


@pytest.mark.parametrize("inside", ["wiki", "shelf"])
def test_a_symlink_to_a_private_folder_is_private(root: Path, inside: str) -> None:
    (root / inside / "kept").mkdir(parents=True)
    (root / inside / "door").symlink_to(root / inside / "kept")
    assert not _read(root, root / inside / "door")


@pytest.mark.parametrize("made", [False, True])
def test_a_private_folder_in_other_capitals_is_private(root: Path, made: bool) -> None:
    require("case_folding_volume")
    if made:
        (root / "wiki" / "kept").mkdir(parents=True)
    assert not _read(root, root / "wiki" / "KEPT")
