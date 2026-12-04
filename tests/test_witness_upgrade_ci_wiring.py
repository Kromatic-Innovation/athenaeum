# SPDX-License-Identifier: Apache-2.0
"""The witness upgrade check (athenaeum#3307) runs in CI with both
installers and gates the merge through ``CI Required``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def _workflow() -> dict[str, Any]:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def test_job_runs_the_upgrade_test_with_pip_and_uv() -> None:
    job = _workflow()["jobs"]["witness-upgrade"]
    assert job["strategy"]["matrix"]["tool"] == ["pip", "uv"]
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    assert "tests/test_witness_upgrade.py" in runs
    assert "--noconftest" in runs
    assert "ATHENAEUM_WITNESS_UPGRADE_WHEEL" in runs
    env = next(step["env"] for step in job["steps"] if "env" in step)
    assert env["ATHENAEUM_WITNESS_UPGRADE_TOOL"] == "${{ matrix.tool }}"


def test_ci_required_gates_on_it() -> None:
    job = _workflow()["jobs"]["ci-required"]
    assert "witness-upgrade" in job["needs"]
    step = job["steps"][0]
    assert step["env"]["WITNESS_UPGRADE_RESULT"] == "${{ needs.witness-upgrade.result }}"
    assert '"witness-upgrade:$WITNESS_UPGRADE_RESULT"' in step["run"]
