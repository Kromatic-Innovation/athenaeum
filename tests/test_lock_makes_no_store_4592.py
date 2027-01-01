# SPDX-License-Identifier: Apache-2.0
"""A command that takes the run lock makes no folder for a store that is not there
(athenaeum#4592)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.cli import main


@pytest.mark.parametrize(
    "command", [["run"], ["ingest"], ["session-end"], ["drops", "restore", "abc"]], ids=" ".join
)
def test_a_missing_store_stays_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    root = tmp_path / "nope"

    assert main([*command, "--path", str(root)]) == 1

    assert not root.exists()
    assert str(root) in capsys.readouterr().err
