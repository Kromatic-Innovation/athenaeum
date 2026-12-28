# SPDX-License-Identifier: Apache-2.0
"""``athenaeum doctor`` reports a service unit that passes a flag the CLI no longer takes.

A unit that still passes a removed flag exits at once every time its service
manager starts it, and nothing else reports it: the removed-key check reads the
config file and the environment, not a unit's arguments.
"""

from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

from athenaeum import doctor


def _check(home: Path) -> doctor.CheckResult:
    from athenaeum.cli import build_parser

    return doctor.check_service_unit_flags(home=home, cli_parser=build_parser)


def _plist(home: Path, name: str, args: list[str]) -> None:
    folder = home / "Library" / "LaunchAgents"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.plist").write_bytes(
        plistlib.dumps({"Label": "unit", "ProgramArguments": args})
    )


def _service(home: Path, name: str, exec_start: str) -> None:
    folder = home / ".config" / "systemd" / "user"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.service").write_text(
        f"[Unit]\nDescription=x\n\n[Service]\nExecStart={exec_start}\n", encoding="utf-8"
    )


def test_no_units_is_ok(tmp_path: Path) -> None:
    result = _check(tmp_path)
    assert result.name == "service_unit_flags" and result.status == "ok"


def test_a_launchd_unit_passing_a_removed_flag_fails_and_is_named(tmp_path: Path) -> None:
    _plist(
        tmp_path,
        "org.example.memory-serve",
        ["/opt/tools/bin/athenaeum", "serve", "--transport", "http", "--audience", "owner"],
    )
    result = _check(tmp_path)
    assert result.status == "fail"
    assert "org.example.memory-serve.plist" in result.detail
    assert "--audience" in result.detail and "--transport" not in result.detail


def test_a_systemd_unit_passing_a_removed_flag_fails_and_is_named(tmp_path: Path) -> None:
    _service(
        tmp_path, "memory-serve", "/usr/local/bin/athenaeum serve --audience=owner --port 9000"
    )
    result = _check(tmp_path)
    assert result.status == "fail"
    assert "memory-serve.service" in result.detail and "--audience" in result.detail
    assert "--port" not in result.detail


def test_a_unit_run_as_a_python_module_is_read_too(tmp_path: Path) -> None:
    _plist(tmp_path, "org.example.m", ["/usr/bin/python3", "-m", "athenaeum", "serve", "--bogus"])
    assert _check(tmp_path).status == "fail"


def test_current_flags_pass(tmp_path: Path) -> None:
    _plist(
        tmp_path,
        "org.example.ok",
        ["/opt/tools/bin/athenaeum", "serve", "--transport", "http", "--profile", "remote"],
    )
    _service(tmp_path, "ok", "/usr/local/bin/athenaeum ingest --if-triggered")
    result = _check(tmp_path)
    assert result.status == "ok" and "2 unit(s)" in result.detail


def test_a_unit_of_another_program_is_never_judged(tmp_path: Path) -> None:
    _plist(tmp_path, "org.example.other", ["/usr/bin/othertool", "serve", "--audience", "x"])
    _plist(tmp_path, "org.example.wrapped", ["/bin/sh", "-c", "athenaeum serve --audience x"])
    _service(tmp_path, "other", "/usr/bin/othertool --audience x")
    result = _check(tmp_path)
    assert result.status == "ok" and "0 unit(s)" in result.detail


def test_a_file_that_is_not_a_unit_is_listed_as_not_read(tmp_path: Path) -> None:
    folder = tmp_path / "Library" / "LaunchAgents"
    folder.mkdir(parents=True)
    (folder / "broken.plist").write_bytes(b"not a plist")
    _service(tmp_path, "unbalanced", "/usr/local/bin/athenaeum serve --audience 'owner")
    result = _check(tmp_path)
    assert result.status == "warn"
    assert "broken.plist (not a readable unit)" in result.detail
    assert "unbalanced.service (not a readable unit)" in result.detail


def test_a_plist_with_two_dashes_in_a_comment_is_judged(tmp_path: Path) -> None:
    """launchd accepts the comment, so the unit runs; the flags after it count."""
    _plist(tmp_path, "org.example.a", ["/opt/tools/bin/athenaeum", "serve", "--no-such-flag"])
    path = tmp_path / "Library" / "LaunchAgents" / "org.example.a.plist"
    comment = b"<!-- started with --no-such-flag --\n on two lines -->\n<dict>"
    path.write_bytes(path.read_bytes().replace(b"<dict>", comment, 1))
    result = _check(tmp_path)
    assert result.status == "fail"
    assert "--no-such-flag" in result.detail and "Not read" not in result.detail


def test_a_value_is_never_printed(tmp_path: Path) -> None:
    _plist(
        tmp_path,
        "org.example.values",
        [
            "/x/athenaeum", "serve",
            "--audience=SECRET-ONE",          # a removed flag with its value attached
            "--bogus", "--SECRET-TWO",        # a removed flag, then its value, flag-shaped
            "--host", "--SECRET-THREE",       # a current flag, then its value, flag-shaped
            "--weird name with spaces=SECRET-FOUR",
        ],
    )  # fmt: skip
    result = _check(tmp_path)
    assert result.status == "fail"
    assert "--audience" in result.detail and "--bogus" in result.detail
    assert "(an option)" in result.detail
    assert "SECRET" not in result.detail and "--host" not in result.detail


def test_a_unit_name_is_printed_without_control_characters(tmp_path: Path) -> None:
    _plist(tmp_path, "evil\nname\x1b[31m", ["/x/athenaeum", "serve", "--audience", "x"])
    result = _check(tmp_path)
    assert result.status == "fail"
    assert "\n" not in result.detail and "\x1b" not in result.detail
    assert "evil?name??31m.plist" in result.detail


def test_a_linked_unit_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    _plist(outside, "real", ["/x/athenaeum", "serve", "--audience", "x"])
    folder = tmp_path / "home" / "Library" / "LaunchAgents"
    folder.mkdir(parents=True)
    (folder / "linked.plist").symlink_to(outside / "Library" / "LaunchAgents" / "real.plist")
    result = _check(tmp_path / "home")
    assert result.status == "warn" and "linked.plist (a symbolic link)" in result.detail
    assert "--audience" not in result.detail


def test_a_unit_over_the_size_cap_is_not_judged_from_its_start(tmp_path: Path) -> None:
    padding = "#" * (doctor._UNIT_MAX_BYTES + 10)
    folder = tmp_path / ".config" / "systemd" / "user"
    folder.mkdir(parents=True)
    (folder / "big.service").write_text(
        f"[Service]\nExecStart=/x/athenaeum serve --audience x\n{padding}\n", encoding="utf-8"
    )
    result = _check(tmp_path)
    assert result.status == "warn" and "big.service (larger than" in result.detail
    assert "--audience" not in result.detail


@pytest.mark.usefixtures("cron_host")
def test_doctor_on_the_command_line_fails_and_names_the_unit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.cli import main

    home = tmp_path / "home"
    _plist(home, "org.example.memory-serve", ["/x/athenaeum", "serve", "--audience", "owner"])
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    code = main(
        [
            "doctor",
            "--path",
            str(knowledge),
            "--home",
            str(home),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--claude-config-dir",
            str(tmp_path / "claude"),
        ]  # fmt: skip
    )
    out = capsys.readouterr().out
    assert code != 0
    row = next(line for line in out.splitlines() if "service_unit_flags" in line)
    assert "FAIL" in row and "org.example.memory-serve.plist" in out and "--audience" in out


def test_without_a_parser_nothing_is_judged_and_the_row_says_so(tmp_path: Path) -> None:
    _plist(tmp_path, "org.example.x", ["/x/athenaeum", "serve", "--audience", "owner"])
    result = doctor.check_service_unit_flags(home=tmp_path)
    assert result.status == "ok" and "not checked" in result.detail
