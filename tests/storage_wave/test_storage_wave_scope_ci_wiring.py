# SPDX-License-Identifier: Apache-2.0
"""The storage-wave lane scope check runs in CI (athenaeum#3481).

Before this job, ``scripts/storage_wave_check.py <lane>`` ran only when a lane
chose to run it. A job that exists but is missing from ``CI Required``'s
``needs:`` blocks nothing, and a check step that runs a different command, or
runs without full history, proves nothing; each is asserted against the real
``needs:``/``if:``/``run:`` values, not the rationale comment.

Offline and hermetic: reads the committed workflow file, nothing else.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
JOB = "storage-wave-scope"


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def job(workflow: dict[str, Any]) -> dict[str, Any]:
    jobs = workflow["jobs"]
    assert JOB in jobs, f"`{JOB}` job is missing from ci.yml"
    return jobs[JOB]


def _run_script(job: dict[str, Any]) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_the_required_aggregate_gates_on_it(workflow: dict[str, Any]) -> None:
    ci_required = workflow["jobs"]["ci-required"]
    assert JOB in ci_required["needs"]
    script = _run_script(ci_required)
    for_line = next(line for line in script.splitlines() if line.strip().startswith("for pair in"))
    assert "storage-wave-scope:$STORAGE_WAVE_SCOPE_RESULT" in for_line


def test_it_runs_on_pull_requests(job: dict[str, Any]) -> None:
    assert "github.event_name == 'pull_request'" in job["if"]


def test_it_resolves_the_lane_then_runs_the_check_with_it(job: dict[str, Any]) -> None:
    resolve, check = job["steps"][1], job["steps"][2]
    assert "scripts/storage_wave_check.py --resolve-lane" in resolve["run"]
    assert '"$HEAD_REF"' in resolve["run"]
    assert resolve["env"]["HEAD_REF"] == "${{ github.head_ref }}"
    assert check["run"].strip() == 'python3 scripts/storage_wave_check.py "$LANE"'
    assert check["env"]["LANE"] == "${{ steps.lane.outputs.lane }}"
    assert check["if"] == "steps.lane.outputs.lane != ''"


def test_it_checks_out_full_history(job: dict[str, Any]) -> None:
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["fetch-depth"] == 0


def test_it_can_read_the_issue_a_branch_names(job: dict[str, Any]) -> None:
    assert job["permissions"] == {"contents": "read", "issues": "read"}
