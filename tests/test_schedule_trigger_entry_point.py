# SPDX-License-Identifier: Apache-2.0
"""The supported command-line entry point for trigger evaluation (athenaeum#4161).

A scheduler or launcher outside this repository decides what to do from exactly
what is pinned here: the two commands, their exit codes and the JSON keys they
print. It imports nothing from athenaeum. If a change breaks a test in this
file, it breaks deployed launchers.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum._cmd_index import _record_ingest_trigger_completion
from athenaeum.cli import main


def _root(tmp_path: Path, *, config: str = "", raw_files: int = 0) -> tuple[Path, Path]:
    root = tmp_path / "knowledge"
    (root / "raw" / "sessions").mkdir(parents=True)
    (root / "wiki").mkdir()
    if config:
        (root / "athenaeum.yaml").write_text(config, encoding="utf-8")
    for n in range(raw_files):
        (root / "raw" / "sessions" / f"2026010{n}T000000Z-aaaaaaa{n}.md").write_text(
            "a note\n", encoding="utf-8"
        )
    return root, tmp_path / "cache"


def _args(root: Path, cache: Path, flag: str) -> list[str]:
    return ["ingest", flag, "--path", str(root), "--cache-dir", str(cache)]


class TestVerdictContract:
    def test_fired_verdict_shape_and_exit_code(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config = "librarian:\n  reasoning_triggers:\n    backlog_files: 2\n"
        root, cache = _root(tmp_path, config=config, raw_files=2)

        rc = main(_args(root, cache, "--evaluate-only"))

        payload = json.loads(capsys.readouterr().out)
        assert rc == 2
        assert payload == {
            "command": "ingest",
            "mode": "evaluate-only",
            "fired": True,
            "trigger": "backlog-files",
            "backlog_files": 2,
            "backlog_bytes": 14,
            "seconds_since_last_run": None,
            "exit_code": 2,
        }

    def test_not_fired_exits_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root, cache = _root(tmp_path)
        _record_ingest_trigger_completion(cache)

        rc = main(_args(root, cache, "--evaluate-only"))

        payload = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert payload["fired"] is False
        assert payload["trigger"] == "none"
        assert payload["backlog_files"] == 0
        assert 0 <= payload["seconds_since_last_run"] < 60


class TestFailedEvaluation:
    @pytest.mark.parametrize("flag", ["--evaluate-only", "--if-triggered"])
    def test_error_goes_to_stderr_and_exits_one(
        self,
        flag: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import athenaeum._cmd_index as cmd_index_mod

        def _boom(*args: object, **kwargs: object) -> None:
            raise ImportError("cannot import name 'load_config'")

        monkeypatch.setattr(cmd_index_mod, "_evaluate_ingest_trigger", _boom)
        root, cache = _root(tmp_path)

        rc = main(_args(root, cache, flag))

        captured = capsys.readouterr()
        assert rc == 1
        assert "trigger evaluation failed" in captured.err
        assert "cannot import name 'load_config'" in captured.err
        payload = json.loads(captured.out)
        assert payload["exit_code"] == 1
        assert "load_config" in payload["error"]

    @pytest.mark.parametrize("kind", ["lock", "vault"])
    def test_typed_errors_keep_their_own_exit_code(
        self,
        kind: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import athenaeum._cmd_index as cmd_index_mod
        from athenaeum.storage import LockHeld, UndeclaredVaultDataError

        error, code = (
            (LockHeld(tmp_path / "lock", None), 75)
            if kind == "lock"
            else (UndeclaredVaultDataError("undeclared vault data"), 2)
        )

        def _boom(*args: object, **kwargs: object) -> None:
            raise error

        monkeypatch.setattr(cmd_index_mod, "_evaluate_ingest_trigger", _boom)
        root, cache = _root(tmp_path)

        rc = main(_args(root, cache, "--if-triggered"))

        captured = capsys.readouterr()
        assert rc == code
        assert "trigger evaluation failed" not in captured.err
        assert "error:" in captured.err
