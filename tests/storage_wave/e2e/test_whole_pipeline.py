# SPDX-License-Identifier: Apache-2.0
"""The whole pipeline, unfiltered (athenaeum#3520).

A lane's acceptance test answers only for that lane's own modules
(``Guard(lane=...)``). This test is the one place that blames every module: each
phase runs under ``Guard()`` on the memory config and on plain files without git.
It runs in the default selection: athenaeum#3225 removed the legacy modules and
the ``storage_wave`` marker.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.storage_wave.e2e.pipeline import PHASES
from tests.storage_wave.support import Guard, files_no_git_config, memory_config


@pytest.mark.parametrize("phase", sorted(PHASES))
def test_memory_leaves_no_trace(phase: str, tmp_path: Path) -> None:
    token = tmp_path / "knowledge-root-token"
    guard = Guard()
    error = PHASES[phase](token, memory_config(), guard)
    assert not token.exists(), f"{phase}: {token.name} was created (raised: {error})"
    assert not guard.disk and not guard.processes, (
        f"{phase}: {len(guard.disk)} disk, {len(guard.processes)} process call(s) outside "
        f"athenaeum.storage; first: {(guard.disk + guard.processes)[:3]} (raised: {error})"
    )
    assert error is None, f"{phase}: the entry point raised: {error}"


@pytest.mark.parametrize("phase", sorted(PHASES))
def test_plain_files_without_git_run_no_process(phase: str, tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    guard = Guard()
    error = PHASES[phase](root, files_no_git_config(), guard)
    assert not guard.git and not guard.processes and not guard.disk, (
        f"{phase}: {len((guard.git + guard.processes + guard.disk))} call(s) outside "
        f"athenaeum.storage; first: {(guard.git + guard.processes + guard.disk)[:3]} "
        f"(raised: {error})"
    )
    assert error is None, f"{phase}: the entry point raised: {error}"
