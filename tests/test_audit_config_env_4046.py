# SPDX-License-Identifier: Apache-2.0
"""``athenaeum audit`` reads ``config.env`` before it picks its model (athenaeum#4046)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from tests.environ_support import child_environ

_REPO = Path(__file__).resolve().parent.parent

# A subprocess, because the config.env loader writes into ``os.environ``.
_PROBE = """
import sys

import athenaeum.audit
from athenaeum import cli


def report(*args, **kwargs):
    print("MODEL", kwargs["model"])
    raise SystemExit(0)


athenaeum.audit.build_audit_report = report
cli.main(sys.argv[1:])
"""


def _model_used(tmp_path: Path, *extra: str) -> str:
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "config.env").write_text("ATHENAEUM_CLASSIFY_MODEL=model-from-config-env\n")
    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "a-page.md").write_text("---\nuid: aaaa0001\nname: A\ntype: person\n---\n\nA.\n")
    env = child_environ({k: v for k, v in os.environ.items() if k != "ATHENAEUM_CLASSIFY_MODEL"})
    env.update(
        HOME=str(tmp_path / "home"),
        ATHENAEUM_CACHE_DIR=str(cache),
        PYTHONPATH=str(_REPO / "src"),
    )
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            _PROBE,
            "audit",
            "--path",
            str(tmp_path / "knowledge"),
            "--mechanical-dry-run",
            *extra,
        ],
        env=child_environ(env),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.split("MODEL ", 1)[1].strip()


def test_a_model_set_only_in_config_env_is_used(tmp_path: Path) -> None:
    assert _model_used(tmp_path) == "model-from-config-env"


def test_the_model_flag_still_wins(tmp_path: Path) -> None:
    assert _model_used(tmp_path, "--model", "model-from-flag") == "model-from-flag"
