# SPDX-License-Identifier: Apache-2.0
"""``athenaeum doctor`` fails when an enabled feature's package is missing
(athenaeum#3872). Import availability is injected (``importable=``) or
monkeypatched (``doctor._importable``); no package is ever uninstalled."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from athenaeum import doctor
from tests.test_doctor import _run_healthy, healthy_install  # noqa: F401

_WITNESS_ENV = "ATHENAEUM_WITNESS_LEDGER_ENABLED"


def _missing(*names: str):
    return lambda name: name not in names


def _write_yaml(healthy_install: dict, text: str) -> None:  # noqa: F811
    (healthy_install["knowledge_root"] / "athenaeum.yaml").write_text(text, encoding="utf-8")


def _log_import_error(cache_dir: Path, ts: datetime) -> None:
    line = json.dumps({"ts": ts.isoformat(), "error": "ModuleNotFoundError", "import_error": True})
    with (cache_dir / "witness_hook_errors.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


# -- search backend ---------------------------------------------------------


def test_explicit_vector_without_chromadb_fails_naming_package_and_extra() -> None:
    r = doctor.check_search_backend_package("vector", importable=_missing("chromadb"))
    assert r.status == "fail"
    assert "chromadb" in r.detail
    assert 'pip install "athenaeum[vector]"' in r.fix


def test_explicit_vector_with_chromadb_is_ok() -> None:
    r = doctor.check_search_backend_package("vector", importable=_missing())
    assert r.status == "ok"


@pytest.mark.parametrize("configured", ["fts5", "keyword", None])
def test_non_vector_backend_is_skip(configured: str | None) -> None:
    r = doctor.check_search_backend_package(configured, importable=_missing("chromadb"))
    assert r.status == "skip"


# -- witness package ---------------------------------------------------------


def test_witness_enabled_by_env_without_package_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_WITNESS_ENV, "true")
    r = doctor.check_witness_package({}, tmp_path, importable=_missing("athenaeum_witness"))
    assert r.status == "fail"
    assert "athenaeum_witness" in r.detail
    assert 'pip install "athenaeum[witness]"' in r.fix


def test_witness_enabled_by_yaml_without_package_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_WITNESS_ENV, raising=False)
    cfg = {"librarian": {"witness_ledger_enabled": True}}
    r = doctor.check_witness_package(cfg, tmp_path, importable=_missing("athenaeum_witness"))
    assert r.status == "fail"


def test_witness_enabled_by_cached_config_env_without_package_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_WITNESS_ENV, raising=False)
    (tmp_path / "config.env").write_text(f"{_WITNESS_ENV}=1\n", encoding="utf-8")
    r = doctor.check_witness_package({}, tmp_path, importable=_missing("athenaeum_witness"))
    assert r.status == "fail"


def test_witness_enabled_with_package_is_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_WITNESS_ENV, "1")
    assert doctor.check_witness_package({}, tmp_path, importable=_missing()).status == "ok"


def test_witness_off_is_skip_even_when_package_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_WITNESS_ENV, raising=False)
    r = doctor.check_witness_package({}, tmp_path, importable=_missing("athenaeum_witness"))
    assert r.status == "skip"
    monkeypatch.setenv(_WITNESS_ENV, "0")
    r = doctor.check_witness_package(
        {"librarian": {"witness_ledger_enabled": True}},
        tmp_path,
        importable=_missing("athenaeum_witness"),
    )
    assert r.status == "skip"  # env off wins over yaml, as in the hook


# -- mcp packages ------------------------------------------------------------

_REGISTERED = doctor.CheckResult("mcp", "ok", "registered")


@pytest.mark.parametrize("gone", ["mcp", "fastmcp"])
def test_registered_mcp_without_package_fails(gone: str) -> None:
    r = doctor.check_mcp_packages(_REGISTERED, importable=_missing(gone))
    assert r.status == "fail"
    assert gone in r.detail
    assert 'pip install "athenaeum[mcp]"' in r.fix


def test_registered_mcp_with_packages_is_ok() -> None:
    assert doctor.check_mcp_packages(_REGISTERED, importable=_missing()).status == "ok"


@pytest.mark.parametrize("status", ["warn", "fail", "skip"])
def test_unregistered_mcp_is_skip(status: str) -> None:
    mcp = doctor.CheckResult("mcp", status, "x")  # type: ignore[arg-type]
    assert doctor.check_mcp_packages(mcp, importable=_missing("mcp", "fastmcp")).status == "skip"


# -- witness hook errors -----------------------------------------------------


def test_import_error_newer_than_last_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_WITNESS_ENV, "true")
    now = datetime.now(timezone.utc)
    _log_import_error(tmp_path, now)
    r = doctor.check_witness_hook_errors(
        {}, tmp_path, last_write=lambda: (now - timedelta(hours=13)).isoformat()
    )
    assert r.status == "fail"
    assert "athenaeum_witness" in r.detail
    assert 'pip install "athenaeum[witness]"' in r.fix


def test_import_error_with_no_ledger_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_WITNESS_ENV, "true")
    _log_import_error(tmp_path, datetime.now(timezone.utc))
    assert doctor.check_witness_hook_errors({}, tmp_path, last_write=lambda: None).status == "fail"


def test_import_error_older_than_last_write_is_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_WITNESS_ENV, "true")
    now = datetime.now(timezone.utc)
    _log_import_error(tmp_path, now - timedelta(days=2))
    r = doctor.check_witness_hook_errors({}, tmp_path, last_write=lambda: now.isoformat())
    assert r.status == "ok"


def test_non_import_error_records_and_empty_log_are_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_WITNESS_ENV, "true")
    assert doctor.check_witness_hook_errors({}, tmp_path, last_write=lambda: None).status == "ok"
    line = json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "error": "OSError"})
    (tmp_path / "witness_hook_errors.jsonl").write_text(line + "\n", encoding="utf-8")
    assert doctor.check_witness_hook_errors({}, tmp_path, last_write=lambda: None).status == "ok"


def test_hook_errors_skip_when_witness_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_WITNESS_ENV, raising=False)
    _log_import_error(tmp_path, datetime.now(timezone.utc))
    assert doctor.check_witness_hook_errors({}, tmp_path, last_write=lambda: None).status == "skip"


# -- end to end through run_checks / the exit code ---------------------------


def test_healthy_install_with_features_off_exits_zero(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.delenv(_WITNESS_ENV, raising=False)
    results = _run_healthy(healthy_install)
    by = {r.name: r for r in results}
    assert by["witness_package"].status == "skip"
    assert by["witness_hook_errors"].status == "skip"
    assert by["search_backend_package"].status == "skip"
    assert doctor.exit_code(results) == 0


def test_each_condition_makes_doctor_exit_one(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(doctor, "_importable", lambda name: False)
    monkeypatch.setenv(_WITNESS_ENV, "true")
    _write_yaml(healthy_install, "search_backend: vector\n")
    results = _run_healthy(healthy_install)
    failed = {r.name for r in results if r.status == "fail"}
    assert {"search_backend_package", "witness_package", "mcp_packages"} <= failed
    assert doctor.exit_code(results) == 1
    report = doctor.format_report(results)
    for extra in ("vector", "witness", "mcp"):
        assert f'pip install "athenaeum[{extra}]"' in report
