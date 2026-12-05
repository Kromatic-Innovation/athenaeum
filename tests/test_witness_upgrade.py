# SPDX-License-Identifier: Apache-2.0
"""Upgrading from a release that shipped the in-tree witness package
(athenaeum#3307).

Every athenaeum release from 0.23.5 up to the move carried a second top-level
package, ``promptwitness``, inside the athenaeum wheel. The witness ledger
now comes from the separate ``athenaeum-witness`` distribution (import
``athenaeum_witness``). This test installs a published release that still
carries the old package, upgrades it to the candidate wheel with the
``witness`` extra, and checks the result with the installer actually used:

- ``import athenaeum_witness`` works, at the version the extra pins, and
  every file the distribution's RECORD lists is on disk (an upgrade that
  removed files belonging to the newly installed distribution would show up
  here);
- ``import promptwitness`` fails, so the old in-tree files are gone, and so
  is the old ``promptwitness`` console script;
- the ``athenaeum-witness`` console script exists.

It needs the network (PyPI) and a built wheel, so it runs only when
``ATHENAEUM_WITNESS_UPGRADE_WHEEL`` names the candidate wheel. CI's
``witness-upgrade`` job sets it, once with pip and once with uv
(``ATHENAEUM_WITNESS_UPGRADE_TOOL``).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

WHEEL = os.environ.get("ATHENAEUM_WITNESS_UPGRADE_WHEEL", "")
TOOL = os.environ.get("ATHENAEUM_WITNESS_UPGRADE_TOOL", "pip")
FROM_VERSION = os.environ.get("ATHENAEUM_WITNESS_UPGRADE_FROM", "0.31.0")

pytestmark = pytest.mark.skipif(
    not WHEEL, reason="set ATHENAEUM_WITNESS_UPGRADE_WHEEL to the candidate wheel to run"
)

_PROBE = r"""
import importlib, importlib.metadata as md, json, pathlib, shutil
out = {}
try:
    import athenaeum_witness
    out["witness_version"] = athenaeum_witness.__version__
    dist = md.distribution("athenaeum-witness")
    missing = [
        str(f) for f in (dist.files or [])
        if not str(f).endswith(".pyc") and not pathlib.Path(dist.locate_file(f)).exists()
    ]
    out["witness_missing_files"] = missing
    out["witness_file_count"] = len(dist.files or [])
except Exception as exc:
    out["witness_error"] = repr(exc)
try:
    importlib.import_module("promptwitness")
    out["old_package_importable"] = True
except ImportError:
    out["old_package_importable"] = False
out["athenaeum_version"] = md.version("athenaeum")
print(json.dumps(out))
"""


def _run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, check=True, capture_output=True, text=True, **kwargs)  # type: ignore[call-overload]


def _install(venv: Path, python: Path, requirement: str) -> None:
    if TOOL == "uv":
        uv = shutil.which("uv")
        assert uv, "uv is not on PATH"
        _run([uv, "pip", "install", "--python", str(python), requirement])
    else:
        _run([str(python), "-m", "pip", "install", requirement])


def test_upgrade_from_release_with_in_tree_package(tmp_path: Path) -> None:
    wheel = Path(WHEEL).resolve()
    assert wheel.is_file(), f"candidate wheel not found: {wheel}"
    venv = tmp_path / "venv"
    if TOOL == "uv":
        uv = shutil.which("uv")
        assert uv, "uv is not on PATH"
        _run([uv, "venv", "--python", sys.executable, str(venv)])
    else:
        _run([sys.executable, "-m", "venv", str(venv)])
    bindir = venv / ("Scripts" if os.name == "nt" else "bin")
    python = bindir / ("python.exe" if os.name == "nt" else "python")

    _install(venv, python, f"athenaeum=={FROM_VERSION}")
    before = json.loads(_run([str(python), "-c", _PROBE]).stdout)
    assert before["old_package_importable"] is True, (
        f"athenaeum {FROM_VERSION} should still ship the in-tree package: {before}"
    )
    assert (bindir / "promptwitness").exists()

    _install(venv, python, f"athenaeum[witness] @ {wheel.as_uri()}")
    after = json.loads(_run([str(python), "-c", _PROBE]).stdout)

    assert "witness_error" not in after, after
    assert after["witness_version"].startswith("0.2."), after
    assert after["witness_file_count"] > 0, after
    assert after["witness_missing_files"] == [], after
    assert after["old_package_importable"] is False, after
    assert after["athenaeum_version"] != FROM_VERSION, after
    assert (bindir / "athenaeum-witness").exists()
    assert not (bindir / "promptwitness").exists()
