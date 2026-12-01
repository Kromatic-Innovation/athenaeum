# SPDX-License-Identifier: Apache-2.0
"""Tests may not spy on the stdlib to prove a storage seam (athenaeum#3602).

A monkeypatch of ``pathlib.Path`` methods, ``shutil.*`` or ``builtins.open`` outside
``tests/storage/`` fails here unless it is in ``seam_monkeypatch_allowlist.txt``, which only
shrinks. Count facade calls with the ``facade_io_counts`` fixture instead
(``tests/storage_wave/seam.py``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.storage_wave.seam import (
    FacadeCounts,
    offenders,
    read_allowlist,
    seam_monkeypatches,
)


@pytest.mark.parametrize(
    "line",
    [
        'monkeypatch.setattr(Path, "read_text", fake)',
        'monkeypatch.setattr(pathlib.Path, "write_text", fake)',
        'monkeypatch.setattr("pathlib.Path.read_bytes", fake)',
        'monkeypatch.setattr(shutil, "move", fake)',
        'monkeypatch.setattr("athenaeum.mod.shutil.move", fake)',
        'monkeypatch.setattr(mod.shutil, "copy2", fake)',
        'monkeypatch.setattr(builtins, "open", fake)',
        'monkeypatch.setattr("builtins.open", fake)',
        'mock.patch("shutil.rmtree")',
        'patch.object(Path, "mkdir")',
        'patch("pathlib.Path.unlink")',
        "monkeypatch.setattr(Path, name, fake)",  # a computed name can be any I/O method
        "monkeypatch.setattr(builtins, attr, fake)",
    ],
)
def test_the_lint_rejects_a_seam_monkeypatch(line: str) -> None:
    assert seam_monkeypatches(f"def test_x(monkeypatch):\n    {line}\n"), line


@pytest.mark.parametrize(
    "line",
    [
        'monkeypatch.setattr(mod, "atomic_write_text", fake)',
        'monkeypatch.setattr(StorageFacade, "put", fake)',
        'monkeypatch.setenv("HOME", "x")',
        'patch("athenaeum.mod.helper")',
        'setattr(obj, "read_text", 1)',
    ],
)
def test_the_lint_ignores_other_patches(line: str) -> None:
    assert seam_monkeypatches(f"def test_x(monkeypatch):\n    {line}\n") == []


def test_a_decorator_and_a_with_block_are_scanned() -> None:
    source = (
        '@patch("shutil.move")\ndef test_a(m):\n    pass\n'
        'def test_b():\n    with patch.object(Path, "read_text"):\n        pass\n'
    )
    assert seam_monkeypatches(source) == ["test_a::shutil.move", "test_b::Path.read_text"]


def test_no_new_seam_monkeypatch_outside_tests_storage() -> None:
    new = sorted(offenders() - read_allowlist())
    assert not new, (
        "a test monkeypatches pathlib.Path, shutil or builtins.open: count facade calls with "
        "the `facade_io_counts` fixture instead (tests/storage_wave/seam.py). Do not add it to "
        "seam_monkeypatch_allowlist.txt.\n" + "\n".join(new)
    )


def test_the_allowlist_only_shrinks() -> None:
    stale = sorted(read_allowlist() - offenders())
    assert not stale, (
        "these seam_monkeypatch_allowlist.txt lines no longer match a monkeypatch: delete "
        "them.\n" + "\n".join(stale)
    )


def test_facade_io_counts_counts_reads_and_writes(
    facade_io_counts: FacadeCounts, tmp_path: Path
) -> None:
    from athenaeum.storage.facade import StorageFacade

    class Stub(StorageFacade):
        def __init__(self) -> None:  # no store: the wrappers count, then the original runs
            pass

    stub = Stub()
    for name in ("read", "stat", "put"):
        with pytest.raises(Exception):
            getattr(stub, name)(None)
    assert facade_io_counts.reads == 2
    assert facade_io_counts.writes == 1
