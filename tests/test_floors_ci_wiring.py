# SPDX-License-Identifier: Apache-2.0
"""The `floors` CI job installs exactly the floors pyproject.toml declares (athenaeum#2909).

The job pins `anthropic`, `fastmcp`, `mcp` and `pytest` to their declared minimums. If a
floor is raised in pyproject.toml and the job is not updated, CI keeps testing a
version the package no longer claims to support. Offline: reads two files.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml
from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT = REPO_ROOT / "pyproject.toml"


def _declared_floors() -> dict[str, str]:
    meta = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    extras = meta["optional-dependencies"]
    reqs = [*meta["dependencies"], *extras["mcp"], *extras["dev"], *extras["bench"]]
    floors: dict[str, str] = {}
    for req in reqs:
        m = re.match(r"(anthropic|fastmcp|mcp|pytest)>=([0-9][^,<]*)", req)
        if m:
            name, floor = m.groups()
            assert floors.setdefault(name, floor) == floor, (
                f"pyproject.toml declares two floors for {name}: {floors[name]} and {floor}"
            )
    return floors


def _install_script() -> str:
    job = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))["jobs"]["floors"]
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_floors_job_pins_match_pyproject() -> None:
    floors = _declared_floors()
    assert set(floors) == {"anthropic", "fastmcp", "mcp", "pytest"}
    script = _install_script()
    for name, version in floors.items():
        # A floor written `X.Y` is the release `X.Y.0`.
        version = ".".join((version.split(".") + ["0", "0"])[:3])
        assert f"'{name}=={version}'" in script, (
            f"ci.yml `floors` job does not pin {name}=={version}, the floor "
            "declared in pyproject.toml"
        )


def test_floors_exclude_releases_with_fixed_advisories() -> None:
    # athenaeum#4405: mcp before 2.2.0 and pytest before 9.0.3 have advisories.
    # fastmcp before 4.1.0 turns off the idle-session cleanup mcp 2.2.0 added.
    floors = {name: Version(floor) for name, floor in _declared_floors().items()}
    assert floors["mcp"] >= Version("2.2.0")
    assert floors["pytest"] >= Version("9.0.3")
    assert floors["fastmcp"] >= Version("4.1.0")


def test_floors_job_does_not_gate_the_required_aggregate() -> None:
    # Documented choice: the floors job is an advisory signal.
    needs = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))["jobs"]["ci-required"]["needs"]
    assert "floors" not in needs
