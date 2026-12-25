# SPDX-License-Identifier: Apache-2.0
"""``athenaeum doctor`` reports a service unit that passes a flag the CLI no longer takes.

A unit that still passes a removed flag exits at once every time its service
manager starts it, and nothing else reports it: the removed-key check reads the
config file and the environment, not a unit's arguments.
"""

from __future__ import annotations

import plistlib
from pathlib import Path

from athenaeum import doctor


def _plist(home: Path, name: str, args: list[str]) -> None:
    folder = home / "Library" / "LaunchAgents"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.plist").write_bytes(
        plistlib.dumps({"Label": name, "ProgramArguments": args})
    )


def _service(home: Path, name: str, exec_start: str) -> None:
    folder = home / ".config" / "systemd" / "user"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.service").write_text(
        f"[Unit]\nDescription=x\n\n[Service]\nExecStart={exec_start}\n", encoding="utf-8"
    )


def test_no_units_is_ok(tmp_path: Path) -> None:
    result = doctor.check_service_unit_flags(home=tmp_path)
    assert result.name == "service_unit_flags" and result.status == "ok"


def test_a_launchd_unit_passing_a_removed_flag_fails_and_is_named(tmp_path: Path) -> None:
    _plist(
        tmp_path,
        "org.example.memory-serve",
        ["/opt/tools/bin/athenaeum", "serve", "--transport", "http", "--audience", "owner"],
    )
    result = doctor.check_service_unit_flags(home=tmp_path)
    assert result.status == "fail"
    assert "org.example.memory-serve.plist" in result.detail
    assert "--audience" in result.detail and "--transport" not in result.detail


def test_a_systemd_unit_passing_a_removed_flag_fails_and_is_named(tmp_path: Path) -> None:
    _service(
        tmp_path, "memory-serve", "/usr/local/bin/athenaeum serve --audience=owner --port 9000"
    )
    result = doctor.check_service_unit_flags(home=tmp_path)
    assert result.status == "fail"
    assert "memory-serve.service" in result.detail and "--audience" in result.detail
    assert "--port" not in result.detail


def test_a_unit_run_as_a_python_module_is_read_too(tmp_path: Path) -> None:
    _plist(tmp_path, "org.example.m", ["/usr/bin/python3", "-m", "athenaeum", "serve", "--bogus"])
    assert doctor.check_service_unit_flags(home=tmp_path).status == "fail"


def test_current_flags_pass(tmp_path: Path) -> None:
    _plist(
        tmp_path,
        "org.example.ok",
        ["/opt/tools/bin/athenaeum", "serve", "--transport", "http", "--profile", "remote"],
    )
    _service(tmp_path, "ok", "/usr/local/bin/athenaeum ingest --if-triggered")
    result = doctor.check_service_unit_flags(home=tmp_path)
    assert result.status == "ok" and "2 unit(s)" in result.detail


def test_a_unit_of_another_program_is_never_judged(tmp_path: Path) -> None:
    _plist(tmp_path, "org.example.other", ["/usr/bin/othertool", "serve", "--audience", "x"])
    _plist(tmp_path, "org.example.wrapped", ["/bin/sh", "-c", "athenaeum serve --audience x"])
    _service(tmp_path, "other", "/usr/bin/othertool --audience x")
    result = doctor.check_service_unit_flags(home=tmp_path)
    assert result.status == "ok" and "0 unit(s)" in result.detail


def test_an_unreadable_unit_is_skipped_not_a_crash(tmp_path: Path) -> None:
    folder = tmp_path / "Library" / "LaunchAgents"
    folder.mkdir(parents=True)
    (folder / "broken.plist").write_bytes(b"not a plist")
    assert doctor.check_service_unit_flags(home=tmp_path).status == "ok"


def test_the_check_is_part_of_doctor(tmp_path: Path) -> None:
    import inspect

    assert "check_service_unit_flags(home=home)" in inspect.getsource(doctor.run_checks)
