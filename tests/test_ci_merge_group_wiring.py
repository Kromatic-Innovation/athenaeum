# SPDX-License-Identifier: Apache-2.0
"""``ci.yml`` is ready for a merge queue on ``develop`` (athenaeum#3533).

A merge queue runs the workflow on a temporary ``gh-readonly-queue/develop/pr-N-<sha>``
branch. On that event the payload has no ``pull_request`` key, ``github.head_ref`` and
``github.base_ref`` are empty, and ``GITHUB_HEAD_REF`` is unset. The required aggregate
``CI Required`` must still report a conclusion, and no job may read a pull-request-only
input without a guard, or every queued pull request is ejected.

Each property is one edit away from silently breaking the queue while PR runs stay green,
so the guards are asserted against the real ``if:``/``env:``/``run:`` values, and the
scripts are RUN with a merge_group-shaped environment rather than only read.

Offline and hermetic: reads the committed workflow file and runs scripts against
throwaway git repositories.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.environ_support import child_environ

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
SCRIPTS = REPO_ROOT / "scripts"
QUEUE_BRANCH = "gh-readonly-queue/develop/pr-1-deadbeef"
PR_ONLY_GUARD = "github.event_name == 'pull_request'"

#: Every spelling of an input that exists on a pull request but not on a merge_group event.
PR_ONLY_INPUT = re.compile(
    r"github\.event\.pull_request|github\.head_ref|github\.base_ref|GITHUB_HEAD_REF"
    r"|GITHUB_BASE_REF|github\.event\.number|github\.event\.before|github\.event\.head_commit"
)


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8"))


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML reads the bare key `on` as the boolean True.
    return workflow["on"] if "on" in workflow else workflow[True]


def _step(workflow: dict[str, Any], job: str, name: str) -> dict[str, Any]:
    (step,) = [s for s in workflow["jobs"][job]["steps"] if s.get("name") == name]
    return step


# --- the trigger ------------------------------------------------------------------


def test_it_runs_on_merge_group_checks_requested(workflow: dict[str, Any]) -> None:
    assert _triggers(workflow)["merge_group"] == {"types": ["checks_requested"]}


def test_no_trigger_carries_a_path_filter(workflow: dict[str, Any]) -> None:
    """A required check that a path filter leaves unrun never resolves, so a queued PR
    waits forever."""
    for event, config in _triggers(workflow).items():
        for key in ("paths", "paths-ignore"):
            assert key not in (config or {}), f"{event} has {key}"


def test_the_required_aggregate_reports_on_every_event(workflow: dict[str, Any]) -> None:
    required = workflow["jobs"]["ci-required"]
    assert required["name"] == "CI Required"
    assert required["if"] == "always()"


# --- the guards -------------------------------------------------------------------

#: Jobs and steps allowed to mention a pull-request-only input, with the reason each is safe
#: on a merge_group event. A new use must be added here on purpose, with its own guard.
GUARDED_BY_IF = {
    ("pin-parity", "Layering baselines only shrink"),
    ("storage-wave-scope", "<job if>"),
    ("storage-wave-scope", "Resolve the wave lane from the branch"),
}
TOLERATES_EMPTY = {
    # `PR_TITLE` and `HEAD_COMMIT_MSG` are only a haystack for the `[ci force]` hatch.
    ("check_duplicate", "Detect a redundant run"),
    # `github.event.pull_request.head.sha || github.sha`: the queue commit carries the check-run.
    ("publish_attestation", "Publish attestation ref"),
    # Each input sits in its own `case "$EVENT"` arm; `merge_group` has an arm of its own.
    ("storage-paths-changes", "Decide whether the macOS storage suite is needed"),
}


def _pr_only_uses(workflow: dict[str, Any]) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for job_name, job in workflow["jobs"].items():
        if PR_ONLY_INPUT.search(str(job.get("if", ""))):
            found.add((job_name, "<job if>"))
        for step in job["steps"]:
            if PR_ONLY_INPUT.search(json.dumps(step)):
                found.add((job_name, step.get("name", step.get("id", "?"))))
    return found


def test_every_pull_request_only_input_is_accounted_for(workflow: dict[str, Any]) -> None:
    unaccounted = _pr_only_uses(workflow) - GUARDED_BY_IF - TOLERATES_EMPTY
    assert not unaccounted, (
        f"read a pull-request-only input with no merge_group story: {sorted(unaccounted)}"
    )


def test_the_guarded_steps_are_restricted_to_pull_requests(workflow: dict[str, Any]) -> None:
    storage_wave = workflow["jobs"]["storage-wave-scope"]
    assert PR_ONLY_GUARD in storage_wave["if"]
    assert "&&" in storage_wave["if"]  # an AND, so the guard cannot be short-circuited away
    tier = _step(workflow, "pin-parity", "Layering baselines only shrink")
    assert tier["if"] == PR_ONLY_GUARD


def test_the_publish_fallback_is_the_queue_commit(workflow: dict[str, Any]) -> None:
    step = _step(workflow, "publish_attestation", "Publish attestation ref")
    assert step["env"]["PROVING_SHA"] == "${{ github.event.pull_request.head.sha || github.sha }}"


def test_the_changes_job_reads_the_merge_group_base(workflow: dict[str, Any]) -> None:
    step = _step(
        workflow, "storage-paths-changes", "Decide whether the macOS storage suite is needed"
    )
    assert step["env"]["MERGE_GROUP_BASE_SHA"] == "${{ github.event.merge_group.base_sha }}"
    assert re.search(r"^\s*merge_group\)", step["run"], re.M)
    assert '"$MERGE_GROUP_BASE_SHA" HEAD' in step["run"]


# --- behaviour on a merge_group-shaped environment --------------------------------


def _merge_group_env(**extra: str) -> dict[str, str]:
    env = child_environ(
        {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "GIT_"))}
    )
    env.update(extra)
    return env


def _decide(workflow: dict[str, Any], tmp_path: Path, change: str | None, base: str | None) -> str:
    """Run the changes job's script on a queue-named branch; `change` is the path a queued
    PR adds, `base` says whether `merge_group.base_sha` is supplied."""
    step = _step(
        workflow, "storage-paths-changes", "Decide whether the macOS storage suite is needed"
    )
    git = "git -c user.email=t@t -c user.name=t"
    script = f"git init -q -b develop . && {git} commit -q --allow-empty -m base"
    script += f" && git checkout -q -b {QUEUE_BRANCH}"
    if change:
        script += f" && mkdir -p $(dirname {change}) && echo x > {change} && git add -A"
    script += f" && {git} commit -q --allow-empty -m queued"
    subprocess.run(
        ["bash", "-ec", script], cwd=tmp_path, check=True, env=child_environ(_merge_group_env())
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD~1"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout.strip()
    out = tmp_path / "out"
    out.write_text("")
    env = _merge_group_env(
        EVENT="merge_group",
        BASE_REF="",
        PUSH_BEFORE="",
        MERGE_GROUP_BASE_SHA=sha if base == "given" else "",
        GITHUB_OUTPUT=str(out),
    )
    subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path, env=child_environ(env), check=True)
    (line,) = [ln for ln in out.read_text().splitlines() if ln.startswith("run=")]
    return line.removeprefix("run=")


@pytest.mark.parametrize(
    ("change", "base", "expected"),
    [
        ("docs/guide.md", "given", "false"),  # diffed against the queue's base, not skipped
        ("src/athenaeum/storage/paths.py", "given", "true"),
        ("docs/guide.md", "missing", "true"),  # no base: fail open
    ],
)
def test_the_changes_job_diffs_a_queue_branch_against_its_base(
    workflow: dict[str, Any], tmp_path: Path, change: str, base: str, expected: str
) -> None:
    assert _decide(workflow, tmp_path, change, base) == expected


def test_the_wave_scope_lint_finds_no_lane_on_a_queue_branch() -> None:
    """The scope lint derives its lane from the branch name. On a queue branch, and with
    `GITHUB_HEAD_REF` unset (an empty name), it must resolve to nothing without reading an
    issue, so it cannot fail a queued PR even if its `pull_request` guard were dropped."""
    for branch in (QUEUE_BRANCH, ""):
        # PATH is emptied, so any attempt to run `gh` raises instead of resolving.
        done = subprocess.run(
            [sys.executable, str(SCRIPTS / "storage_wave_check.py"), "--resolve-lane", branch],
            cwd=REPO_ROOT,
            env=child_environ(_merge_group_env(PATH="/nonexistent")),
            capture_output=True,
            text=True,
        )
        assert (done.returncode, done.stdout.strip(), done.stderr) == (0, "", ""), branch


def test_the_duplicate_detector_runs_in_full_on_a_merge_group(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.write_text("")
    done = subprocess.run(
        [
            "bash",
            str(SCRIPTS / "ci-detect-merged-pr.sh"),
            "--event-name",
            "merge_group",
            "--repo",
            "o/r",
            "--commit-message",
            "",
            "--output",
            str(out),
        ],
        env=child_environ(_merge_group_env()),
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0
    assert out.read_text().strip() == "skip=false"


_GREEN = {
    "DUP_RESULT": "success",
    "TEST_RESULT": "success",
    "COVERAGE_RESULT": "success",
    "TYPES_RESULT": "success",
    "PUBLIC_SAFE_LINT_RESULT": "success",
    "CLEAN_VENV_RESULT": "success",
    "PIN_PARITY_RESULT": "success",
    "STORAGE_WAVE_SCOPE_RESULT": "skipped",  # the job is restricted to pull requests
    "STORAGE_PATHS_CHANGES_RESULT": "success",
    "STORAGE_PATHS_NEEDED": "false",
    "STORAGE_PATHS_MACOS_RESULT": "skipped",
    "WITNESS_UPGRADE_RESULT": "success",
    "LOCKED_INSTALL_RESULT": "success",
    "LOCKED_RELEASE_BUILD_RESULT": "success",
}


@pytest.mark.parametrize(
    ("overrides", "green"),
    [
        ({}, True),  # merge_group: the PR-only scope lint is skipped and that is green
        ({"STORAGE_WAVE_SCOPE_RESULT": "failure"}, False),
        ({"STORAGE_WAVE_SCOPE_RESULT": "cancelled"}, False),
    ],
)
def test_the_aggregate_accepts_the_skipped_scope_lint(
    workflow: dict[str, Any], overrides: dict[str, str], green: bool
) -> None:
    (step,) = workflow["jobs"]["ci-required"]["steps"]
    env = _merge_group_env(**{**_GREEN, **overrides})
    result = subprocess.run(["bash", "-c", step["run"]], env=child_environ(env))
    assert (result.returncode == 0) is green
