"""``python -m athenaeum`` runs the same entry point as the console script (athenaeum#3392)."""

from __future__ import annotations

import subprocess
import sys

import athenaeum


def test_python_dash_m_version_matches_console_script() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "athenaeum", "--version"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert athenaeum.__version__ in proc.stdout + proc.stderr


def test_main_module_calls_cli_main() -> None:
    from athenaeum import __main__ as entry
    from athenaeum.cli import main

    assert entry.main is main
