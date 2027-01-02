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
from tests.environ_support import child_environ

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
        '[ "$STORAGE_PATHS_NEEDED" != "false" ] && [ "$STORAGE_PATHS_MACOS_RESULT" != "success" ]'
        in script
    )
    for_line = next(line for line in script.splitlines() if line.strip().startswith("for pair in"))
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


# --- Behavioural tests (athenaeum#3513): the scripts are extracted from ci.yml and RUN,
# so a mutation that keeps the strings but changes what the gate does is caught. ---

import os  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402

_GREEN_ENV = {
    "DUP_RESULT": "success",
    "TEST_RESULT": "success",
    "COVERAGE_RESULT": "success",
    "TYPES_RESULT": "success",
    "PUBLIC_SAFE_LINT_RESULT": "success",
    "CLEAN_VENV_RESULT": "success",
    "PIN_PARITY_RESULT": "success",
    "STORAGE_WAVE_SCOPE_RESULT": "success",
    "STORAGE_PATHS_CHANGES_RESULT": "success",
    "STORAGE_PATHS_NEEDED": "false",
    "STORAGE_PATHS_MACOS_RESULT": "skipped",
    "WITNESS_UPGRADE_RESULT": "success",
    "LOCKED_INSTALL_RESULT": "success",
    "LOCKED_RELEASE_BUILD_RESULT": "success",
}


def _gate(workflow: dict[str, Any], **overrides: str) -> int:
    (step,) = workflow["jobs"]["ci-required"]["steps"]
    env = child_environ({**os.environ, **_GREEN_ENV, **overrides})
    return subprocess.run(
        ["bash", "-c", step["run"]], env=child_environ(env), capture_output=True
    ).returncode


@pytest.mark.parametrize(
    ("overrides", "green"),
    [
        ({}, True),  # non-storage PR: macOS legitimately skipped
        (
            {"STORAGE_PATHS_NEEDED": "true", "STORAGE_PATHS_MACOS_RESULT": "success"},
            True,
        ),  # storage PR, macOS green
        (
            {"STORAGE_PATHS_NEEDED": "true", "STORAGE_PATHS_MACOS_RESULT": "failure"},
            False,
        ),
        (
            {"STORAGE_PATHS_NEEDED": "true", "STORAGE_PATHS_MACOS_RESULT": "skipped"},
            False,
        ),
        (
            {"STORAGE_PATHS_NEEDED": "true", "STORAGE_PATHS_MACOS_RESULT": "cancelled"},
            False,
        ),
        ({"STORAGE_PATHS_NEEDED": "", "STORAGE_PATHS_MACOS_RESULT": "skipped"}, False),
        ({"STORAGE_PATHS_NEEDED": "TRUE", "STORAGE_PATHS_MACOS_RESULT": "skipped"}, False),
        ({"STORAGE_PATHS_NEEDED": "false", "STORAGE_PATHS_MACOS_RESULT": "failure"}, False),
        ({"STORAGE_PATHS_CHANGES_RESULT": "failure"}, False),
        ({"STORAGE_PATHS_CHANGES_RESULT": "cancelled"}, False),
        (
            {
                "STORAGE_PATHS_CHANGES_RESULT": "skipped",
                "STORAGE_PATHS_NEEDED": "",
                "STORAGE_PATHS_MACOS_RESULT": "skipped",
            },
            True,
        ),  # deduped push
        (
            {"STORAGE_PATHS_CHANGES_RESULT": "skipped", "STORAGE_PATHS_MACOS_RESULT": "failure"},
            False,
        ),
    ],
)
def test_the_gate_resolves_every_case(
    workflow: dict[str, Any], overrides: dict[str, str], green: bool
) -> None:
    assert (_gate(workflow, **overrides) == 0) is green


def _decide(
    workflow: dict[str, Any], tmp_path: Path, event: str, setup: str, before: str = ""
) -> str:
    steps = workflow["jobs"][CHANGES_JOB]["steps"]
    (step,) = [s for s in steps if s.get("id") == "decide"]
    git = "git -c user.email=t@t -c user.name=t"
    subprocess.run(
        ["bash", "-ec", f"git init -q -b main . && {git} commit -q --allow-empty -m base"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        ["bash", "-ec", f"git update-ref refs/remotes/origin/main HEAD && {setup}"],
        cwd=tmp_path,
        check=True,
        env=child_environ({
            **os.environ,
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_AUTHOR_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
        }),
    )
    out = tmp_path / "out"
    out.write_text("")
    env = child_environ({
        **os.environ,
        "EVENT": event,
        "BASE_REF": "main",
        "PUSH_BEFORE": before,
        "GITHUB_OUTPUT": str(out),
    })
    subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=tmp_path,
        env=child_environ(env),
        check=True,
        capture_output=True,
    )
    (line,) = [ln for ln in out.read_text().splitlines() if ln.startswith("run=")]
    return line.removeprefix("run=")


def _commit(*paths: str) -> str:
    adds = " && ".join(f"mkdir -p $(dirname {p}) && echo x > {p}" for p in paths)
    return f"{adds} && git add -A && git commit -q -m change"


@pytest.mark.parametrize(
    ("event", "setup", "expected"),
    [
        ("pull_request", _commit("docs/guide.md"), "false"),
        ("pull_request", _commit("src/athenaeum/storage/paths.py"), "true"),
        ("pull_request", _commit("tests/storage/test_x.py"), "true"),
        ("pull_request", _commit("src/athenaeum/config.py"), "true"),
        ("pull_request", _commit("tests/fixtures/a/b.txt"), "true"),
        ("pull_request", _commit(".github/workflows/ci.yml"), "true"),
        ("pull_request", _commit("pyproject.toml"), "true"),
        ("pull_request", _commit("requirements-ci.txt"), "true"),
        ("pull_request", _commit("tests/conftest.py"), "true"),
        ("pull_request", _commit("tests/env_contract.py"), "true"),
        ("pull_request", _commit("tests/store_fakes.py"), "true"),
        ("pull_request", _commit("tests/test_vault_read_grant.py"), "true"),
        ("pull_request", _commit("src/athenaeum/clock.py"), "true"),
        ("pull_request", _commit("src/athenaeum/request_context.py"), "true"),
        ("pull_request", _commit("src/athenaeum/init.py"), "true"),
        ("pull_request", "true", "true"),  # empty diff is not evidence
        ("workflow_dispatch", _commit("docs/guide.md"), "true"),
        # a rename out of storage is a delete of a storage path
        (
            "pull_request",
            "mkdir -p src/athenaeum/storage && echo x > src/athenaeum/storage/a.py"
            " && git add -A && git commit -q -m s && git update-ref refs/remotes/origin/main HEAD"
            " && git mv src/athenaeum/storage/a.py docs_a.py && git commit -q -m mv",
            "true",
        ),
    ],
)
def test_the_changes_job_decides(
    workflow: dict[str, Any], tmp_path: Path, event: str, setup: str, expected: str
) -> None:
    assert _decide(workflow, tmp_path, event, setup) == expected


def test_the_changes_job_fails_open_on_a_diff_error(
    workflow: dict[str, Any], tmp_path: Path
) -> None:
    # base ref that does not exist
    steps = workflow["jobs"][CHANGES_JOB]["steps"]
    (step,) = [s for s in steps if s.get("id") == "decide"]
    subprocess.run(
        [
            "bash",
            "-ec",
            "git init -q -b main . && git -c user.email=t@t -c user.name=t"
            " commit -q --allow-empty -m b",
        ],
        cwd=tmp_path,
        check=True,
    )
    out = tmp_path / "out"
    out.write_text("")
    env = child_environ({
        **os.environ,
        "EVENT": "pull_request",
        "BASE_REF": "nope",
        "PUSH_BEFORE": "",
        "GITHUB_OUTPUT": str(out),
    })
    subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=tmp_path,
        env=child_environ(env),
        check=True,
        capture_output=True,
    )
    assert "run=true" in out.read_text()


@pytest.mark.parametrize("before", ["0000000000000000000000000000000000000000", "deadbeef" * 5, ""])
def test_a_push_with_a_zero_or_unknown_before_runs(
    workflow: dict[str, Any], tmp_path: Path, before: str
) -> None:
    assert _decide(workflow, tmp_path, "push", _commit("docs/guide.md"), before) == "true"


def test_a_push_diffs_the_pushed_range(workflow: dict[str, Any], tmp_path: Path) -> None:
    setup = _commit("docs/guide.md")
    assert _decide(workflow, tmp_path, "push", setup, "HEAD~1") == "false"


def test_a_push_counts_a_rename_out_of_storage_as_a_storage_change(
    workflow: dict[str, Any], tmp_path: Path
) -> None:
    """The push diff, like the pull-request diff, must not collapse a rename (athenaeum#3513).

    Without ``--no-renames`` git reports only the new name of a moved file, so moving a file
    out of ``src/athenaeum/storage/`` would read as a docs-only push and skip the macOS run.
    """
    setup = (
        "mkdir -p src/athenaeum/storage && echo x > src/athenaeum/storage/a.py"
        " && git add -A && git commit -q -m s"
        " && git mv src/athenaeum/storage/a.py docs_a.py && git commit -q -m mv"
    )
    assert _decide(workflow, tmp_path, "push", setup, "HEAD~1") == "true"


def _if_accepts(expr: str, results: dict[str, str], run: str) -> bool:
    """Evaluate the attestation ``if:`` the way GitHub does, after the implicit
    ``success()`` rule: with no status function GitHub prepends ``success()``."""
    py = " ".join(expr.split())
    explicit_status = "!cancelled()" in py or "always()" in py
    py = py.replace("!cancelled()", "True").replace("&&", " and ").replace("||", " or ")
    py = re.sub(r"needs\.([\w-]+)\.outputs\.run", "RUN", py)
    py = re.sub(r"needs\.([\w-]+)\.result", lambda m: repr(results[m.group(1)]), py)
    py = py.replace("RUN", repr(run))
    value = eval(py)
    if explicit_status:
        return bool(value)
    return bool(value) and all(r == "success" for r in results.values())


_ATTEST_GREEN = {
    "check_duplicate": "success",
    "test": "success",
    "coverage": "success",
    "types": "success",
    "public-safe-lint": "success",
    "clean-venv": "success",
    "pin-parity": "success",
    "locked-install": "success",
    "locked-release-build": "success",
    "storage-paths-changes": "success",
    "storage-paths-macos": "success",
}


@pytest.mark.parametrize(
    ("changes", "macos", "run", "expected"),
    [
        ("success", "success", "true", True),
        ("success", "skipped", "false", True),  # non-storage PR still attests
        ("success", "skipped", "true", False),
        ("success", "skipped", "", False),
        ("success", "failure", "true", False),
        ("success", "failure", "false", False),
        ("success", "cancelled", "true", False),
        ("failure", "skipped", "false", False),
        ("skipped", "skipped", "false", False),
    ],
)
def test_the_attestation_condition(
    workflow: dict[str, Any], changes: str, macos: str, run: str, expected: bool
) -> None:
    results = {**_ATTEST_GREEN, "storage-paths-changes": changes, "storage-paths-macos": macos}
    assert _if_accepts(workflow["jobs"]["publish_attestation"]["if"], results, run) is expected


def test_the_attestation_condition_opts_out_of_the_implicit_success(
    workflow: dict[str, Any],
) -> None:
    assert workflow["jobs"]["publish_attestation"]["if"].lstrip().startswith("!cancelled()")


def test_the_macos_job_runs_when_needed_and_not_when_deduped(workflow: dict[str, Any]) -> None:
    expr = " ".join(workflow["jobs"][JOB]["if"].split())
    assert expr == (
        f"needs.check_duplicate.outputs.skip != 'true' && needs.{CHANGES_JOB}.outputs.run == 'true'"
    )
