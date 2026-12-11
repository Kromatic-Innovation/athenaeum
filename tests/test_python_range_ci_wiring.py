# SPDX-License-Identifier: Apache-2.0
"""Python-range handling for the `vector` extra (athenaeum#3873).

Three things, all offline: the `extras-resolve` CI job is wired as a report
(not a gate) for Pythons not yet declared supported; `pyproject.toml` marks
chromadb so `athenaeum[vector]` installs on 3.15; and the runtime message
that replaces the resolver trace says why the vector backend is unavailable.
"""

from __future__ import annotations

import logging
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import search

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT = REPO_ROOT / "pyproject.toml"


def _job() -> dict[str, Any]:
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8"))["jobs"]["extras-resolve"]


def test_extras_resolve_matrix_covers_floor_to_newest() -> None:
    assert _job()["strategy"]["matrix"]["python-version"] == ["3.13", "3.14", "3.15"]


def test_extras_resolve_only_the_floor_can_fail_the_job() -> None:
    job = _job()
    assert job["strategy"]["fail-fast"] is False
    assert "!= '3.13'" in str(job["continue-on-error"])


def test_extras_resolve_does_not_gate_the_required_aggregate() -> None:
    needs = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))["jobs"]["ci-required"]["needs"]
    assert "extras-resolve" not in needs


def test_extras_resolve_covers_every_deploy_extra() -> None:
    script = "\n".join(step.get("run", "") for step in _job()["steps"])
    assert "for extra in mcp vector witness mcp,vector,witness" in script


def test_vector_extra_chromadb_is_marked_off_python_315() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    extras = project["optional-dependencies"]
    (chroma,) = [d for d in extras["vector"] if d.startswith("chromadb")]
    assert chroma.endswith('; python_version < "3.15"')


def test_reason_on_python_315_says_why_and_what_to_do() -> None:
    msg = search._vector_unavailable_reason((3, 15))
    assert "not available on Python 3.15" in msg
    assert "onnxruntime" in msg
    assert "3.13/3.14" in msg
    assert "search_backend: fts5" in msg


def test_reason_on_supported_python_is_the_install_hint() -> None:
    assert "pip install athenaeum[vector]" in search._vector_unavailable_reason((3, 14))


@pytest.fixture
def no_chromadb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "chromadb", None)  # makes `import chromadb` raise


def test_missing_chromadb_error_carries_the_reason(
    no_chromadb: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "version_info", (3, 15, 0, "final", 0))
    with pytest.raises(ImportError, match="not available on Python 3.15"):
        search.VectorBackend()._get_chromadb()


def test_fallback_warning_carries_the_reason(
    no_chromadb: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sys, "version_info", (3, 15, 0, "final", 0))
    monkeypatch.setattr(search.FTS5Backend, "query", lambda self, *a, **k: [])
    with caplog.at_level(logging.WARNING, logger="athenaeum.search"):
        search.VectorBackend().query("anything", tmp_path)
    assert "onnxruntime has no wheel" in caplog.text
    assert "Falling back to the fts5 backend" in caplog.text
