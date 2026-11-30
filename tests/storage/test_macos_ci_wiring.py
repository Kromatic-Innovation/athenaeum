# SPDX-License-Identifier: Apache-2.0
"""The macOS storage job is wired the way it has to be (athenaeum#3505).

The case-alias and Unicode-normalisation tests of the path primitive need a
volume that folds names. Every job in ``ci.yml`` runs on ubuntu, where they
skip, so the fix they pin was never enforced by CI. One workflow runs the
storage suite on macOS in strict environment-contract mode, where a skip is a
failure. Each property below is a one-line edit away from silently restoring
the old state: a job on the wrong runner, without strict mode, or not running
the suite, still shows green.

Offline and hermetic: reads the committed workflow file and the test sources.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from tests import env_contract

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
JOB = "storage-paths-macos"
CHANGES_JOB = "storage-paths-changes"
FOLDING = ("case_folding_volume", "normalisation_folding_volume")


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def job(workflow: dict[str, Any]) -> dict[str, Any]:
    return workflow["jobs"][JOB]


def _test_step(job: dict[str, Any]) -> dict[str, Any]:
    (step,) = [s for s in job["steps"] if "pytest" in s.get("run", "")]
    return step


def test_it_runs_on_macos(job: dict[str, Any]) -> None:
    assert job["runs-on"].startswith("macos")


def test_it_runs_the_whole_storage_suite(job: dict[str, Any]) -> None:
    run = _test_step(job)["run"].split()
    assert "tests/storage" in run
    assert "-k" not in run and "--deselect" not in run and "-m" not in run


def test_every_folding_test_is_in_the_suite_it_runs() -> None:
    """The job names one directory. A folding test anywhere else would skip on every CI
    run again, so a ``require`` of a folding property outside it fails here."""
    elsewhere = []
    for path in sorted((REPO_ROOT / "tests").rglob("test_*.py")):
        if (REPO_ROOT / "tests" / "storage") in path.parents:
            continue
        text = path.read_text(encoding="utf-8")
        if any(f'require("{name}")' in text for name in FOLDING):
            elsewhere.append(str(path.relative_to(REPO_ROOT)))
    assert not elsewhere, elsewhere


def test_a_skipped_folding_test_fails_the_job(job: dict[str, Any]) -> None:
    env = _test_step(job)["env"]
    assert env[env_contract.STRICT_ENV_VAR] == "strict"
    assert not job.get("continue-on-error") and not _test_step(job).get("continue-on-error")


def test_it_runs_when_the_storage_package_or_its_tests_change(workflow: dict[str, Any]) -> None:
    """The path filter lives in the changes job's script (athenaeum#3513): the macOS
    job is gated on its output, and the filter names the storage package and tests."""
    changes = workflow["jobs"][CHANGES_JOB]
    script = "\n".join(step.get("run", "") for step in changes["steps"])
    for needed in (
        "src/athenaeum/storage/*",
        "tests/storage/*",
        "tests/env_contract.py",
        ".github/workflows/ci.yml",
    ):
        assert needed in script, needed
    assert f"needs.{CHANGES_JOB}.outputs.run == 'true'" in workflow["jobs"][JOB]["if"]
    assert CHANGES_JOB in workflow["jobs"][JOB]["needs"]


def test_the_required_aggregate_needs_the_macos_job(workflow: dict[str, Any]) -> None:
    """athenaeum#3513: a red macOS run must block merge, so `CI Required` needs it, and
    needs the changes job so it can tell a legitimate skip from a missing run."""
    required = workflow["jobs"]["ci-required"]
    assert JOB in required["needs"] and CHANGES_JOB in required["needs"]
    script = "\n".join(step.get("run", "") for step in required["steps"])
    env = {k: v for step in required["steps"] for k, v in step.get("env", {}).items()}
    assert env["STORAGE_PATHS_MACOS_RESULT"] == f"${{{{ needs.{JOB}.result }}}}"
    assert env["STORAGE_PATHS_NEEDED"] == f"${{{{ needs.{CHANGES_JOB}.outputs.run }}}}"
    # Needed but not successful (including skipped) fails the gate.
    assert (
        '[ "$STORAGE_PATHS_NEEDED" = "true" ] && [ "$STORAGE_PATHS_MACOS_RESULT" != "success" ]'
        in script
    )
    for_line = next(
        line for line in script.splitlines() if line.strip().startswith("for pair in")
    )
    assert "storage-paths-macos:$STORAGE_PATHS_MACOS_RESULT" in for_line


def test_it_is_not_a_separate_workflow() -> None:
    """A separate path-filtered workflow would be a check that never reports on PRs that
    do not touch storage; the job lives in ci.yml so the aggregate can absorb it."""
    assert not (REPO_ROOT / ".github" / "workflows" / "storage-paths-macos.yml").exists()


def test_the_attestation_is_not_published_over_a_red_macos_run(workflow: dict[str, Any]) -> None:
    publish = workflow["jobs"]["publish_attestation"]
    assert JOB in publish["needs"] and CHANGES_JOB in publish["needs"]
    assert f"needs.{JOB}.result == 'success'" in publish["if"]


def test_the_folding_properties_are_part_of_the_contract() -> None:
    for name in FOLDING:
        assert name in env_contract.PROPERTIES


def test_strict_mode_fails_a_folding_test_on_a_volume_that_does_not_fold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the macOS job relies on: under strict mode an unmet folding property is a
    failure, and without it the same test skips (a Linux or contributor run)."""
    monkeypatch.setitem(
        env_contract.PROPERTIES, "case_folding_volume", ("doc", lambda: "does not fold")
    )
    monkeypatch.delenv(env_contract.STRICT_ENV_VAR, raising=False)
    with pytest.raises(pytest.skip.Exception):
        env_contract.require("case_folding_volume")
    monkeypatch.setenv(env_contract.STRICT_ENV_VAR, "strict")
    with pytest.raises(pytest.fail.Exception):
        env_contract.require("case_folding_volume")


def test_no_storage_test_skips_on_case_or_normalisation_outside_the_contract() -> None:
    """A hand-rolled ``pytest.skip("case-sensitive filesystem")`` is exactly the skip strict
    mode cannot see. A test that needs a folding volume says so with ``require``."""
    offenders = []
    for path in sorted((REPO_ROOT / "tests" / "storage").glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            text = line.strip().lower()
            if not text.startswith(("pytest.skip(", "@pytest.mark.skipif(")):
                continue
            needs_folding = (
                "case-sensitive" in text or "distinguishes" in text or "needs a case" in text
            )
            if needs_folding:
                offenders.append(f"{path.name}:{number}: {line.strip()}")
    assert not offenders, offenders
