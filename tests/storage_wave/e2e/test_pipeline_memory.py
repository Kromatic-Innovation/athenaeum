# SPDX-License-Identifier: Apache-2.0
"""The pipeline on the memory backend: nothing is created on disk (athenaeum#3242).

The knowledge root is a token that never exists. A phase passes when its entry
point leaves the token absent and makes no file, directory or process call
outside ``athenaeum.storage``. Today each phase fails because the entry point
creates the root or touches the disk directly (or because the main store cannot
be configured as memory at all; see ``support.memory_config``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.storage_wave.e2e.pipeline import PHASES
from tests.storage_wave.support import Guard, memory_config

pytestmark = pytest.mark.storage_wave


def _run(phase: str, tmp_path: Path) -> None:
    token = tmp_path / "knowledge-root-token"
    guard = Guard()
    error = PHASES[phase](token, memory_config(), guard)
    assert not token.exists(), (
        f"{phase}: the knowledge root token {token.name} was created on disk"
        f" (entry point raised: {error})"
    )
    assert not guard.disk and not guard.processes, (
        f"{phase}: {len(guard.disk)} disk and {len(guard.processes)} process call(s) outside "
        f"athenaeum.storage; first: {(guard.disk + guard.processes)[:3]} "
        f"(entry point raised: {error})"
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
