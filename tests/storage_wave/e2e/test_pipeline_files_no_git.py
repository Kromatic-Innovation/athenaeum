# SPDX-License-Identifier: Apache-2.0
"""The pipeline on plain files with ``storage.history: none``: no ``git`` runs (athenaeum#3242).

A phase passes when no ``git`` subprocess is started and no code outside
``athenaeum.storage`` runs a process or touches the disk itself. The compile phase
calls ``librarian.run``, not the ``athenaeum run`` command that refuses a store
without ``.git`` (athenaeum#3219).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.storage_wave.e2e.pipeline import PHASES
from tests.storage_wave.support import Guard, files_no_git_config

pytestmark = pytest.mark.storage_wave


def _run(phase: str, tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    guard = Guard()
    error = PHASES[phase](root, files_no_git_config(), guard)
    assert not guard.git, (
        f"{phase}: git subprocess(es) ran on a store with storage.history: none: "
        f"{guard.git[:3]} (entry point raised: {error})"
    )
    assert not guard.processes, (
        f"{phase}: process call(s) outside athenaeum.storage: {guard.processes[:3]} "
        f"(entry point raised: {error})"
    )
    assert not guard.disk, (
        f"{phase}: {len(guard.disk)} direct disk call(s) outside athenaeum.storage; "
        f"first: {guard.disk[:3]} (entry point raised: {error})"
    )
    assert error is None, f"{phase}: the entry point raised: {error}"


def test_intake(tmp_path: Path) -> None:
    _run("intake", tmp_path)


def test_compile(tmp_path: Path) -> None:
    _run("compile", tmp_path)


def test_merge(tmp_path: Path) -> None:
    _run("merge", tmp_path)


def test_corrections(tmp_path: Path) -> None:
    _run("corrections", tmp_path)


def test_retire(tmp_path: Path) -> None:
    _run("retire", tmp_path)


def test_recall(tmp_path: Path) -> None:
    _run("recall", tmp_path)
