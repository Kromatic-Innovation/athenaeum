# SPDX-License-Identifier: Apache-2.0
"""Lock contention: holder naming, the scheduled run's wait, one exit code (athenaeum#3362)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest

from athenaeum import _cmd_run, cli
from athenaeum._cli_shared import EXIT_LOCK_HELD, _acquire_or_exit
from athenaeum.config import resolve_lock_timeout
from athenaeum.runlock import LockHeld, RunLock, read_holder
from athenaeum.store import holder_command


class TestHolderNamed:
    def test_refusal_names_command_and_label_next_to_pid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["/usr/bin/athenaeum", "ingest", "--if-triggered"])
        monkeypatch.setenv("ATHENAEUM_RUN_TYPE", "triggered-compile")
        holder = RunLock(tmp_path).acquire()
        try:
            with pytest.raises(LockHeld) as excinfo:
                RunLock(tmp_path).acquire()
        finally:
            holder.release()
        message = str(excinfo.value)
        assert "command `athenaeum ingest --if-triggered`" in message
        assert "label triggered-compile" in message
        assert message.index("PID") < message.index("command `")

    def test_command_keeps_flag_names_drops_values_and_truncates(self) -> None:
        text = holder_command(
            ["athenaeum", "run", "--api-key=sk-secret", "--path", "/home/x/kb", "tail-arg"]
        )
        assert text == "athenaeum run --api-key --path"
        assert len(holder_command(["athenaeum", "x" * 500])) <= 120

    def test_lockfile_without_command_field_still_renders(self, tmp_path: Path) -> None:
        lockfile = tmp_path / ".athenaeum.lock"
        lockfile.write_text("pid: 1\ntimestamp: 2020-01-01T00:00:00+00:00\nhost: old\n")
        message = str(LockHeld(lockfile, read_holder(lockfile)))
        assert "PID 1" in message
        assert "command `" not in message


class TestBoundedWait:
    def test_held_lock_then_release_lets_run_proceed(self, tmp_path: Path) -> None:
        holder = RunLock(tmp_path).acquire()
        now = [0.0]
        sleeps: list[float] = []

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += seconds
            if len(sleeps) == 3:
                holder.release()

        waiter = RunLock(tmp_path, wait=3600, sleep=fake_sleep, monotonic=lambda: now[0])
        try:
            waiter.acquire()
            assert waiter.acquired
            assert len(sleeps) == 3
        finally:
            waiter.release()
            holder.release()

    def test_wait_bound_expires_with_lock_held(self, tmp_path: Path) -> None:
        holder = RunLock(tmp_path).acquire()
        now = [0.0]

        def fake_sleep(seconds: float) -> None:
            now[0] += 100.0

        try:
            with pytest.raises(LockHeld):
                RunLock(tmp_path, wait=250, sleep=fake_sleep, monotonic=lambda: now[0]).acquire()
            assert holder.acquired  # a waiter never breaks a live lock
        finally:
            holder.release()


class TestRunDefaultsAndExit:
    def test_run_default_wait_is_used_unless_overridden(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_LOCK_TIMEOUT", raising=False)
        assert resolve_lock_timeout(None, default=3600.0) == 3600.0
        assert resolve_lock_timeout(None) == 0.0
        assert resolve_lock_timeout({"librarian": {"lock_timeout": 0}}, default=3600.0) == 0.0
        assert resolve_lock_timeout({"librarian": {"lock_timeout": 90}}, default=3600.0) == 90.0
        monkeypatch.setenv("ATHENAEUM_LOCK_TIMEOUT", "0")
        assert resolve_lock_timeout(None, default=3600.0) == 0.0

    def test_run_waits_by_default_and_flag_overrides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_LOCK_TIMEOUT", raising=False)
        seen: list[float] = []
        real_init = RunLock.__init__

        def spy(self: RunLock, root: Path | str, **kwargs: object) -> None:
            seen.append(float(kwargs["wait"]))  # type: ignore[arg-type]
            real_init(self, root, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(RunLock, "__init__", spy)
        for wait in (None, 5.0):
            lock = _acquire_or_exit(
                tmp_path,
                argparse.Namespace(wait=wait),
                None,
                default_wait=_cmd_run.RUN_DEFAULT_LOCK_WAIT_SECONDS,
            )
            assert isinstance(lock, RunLock)
            lock.release()
        assert seen == [_cmd_run.RUN_DEFAULT_LOCK_WAIT_SECONDS, 5.0]

    def test_other_commands_still_fail_fast_by_default(self, tmp_path: Path) -> None:
        holder = RunLock(tmp_path).acquire()
        try:
            rc = _acquire_or_exit(tmp_path, argparse.Namespace(wait=None), None)
        finally:
            holder.release()
        assert rc == EXIT_LOCK_HELD == 75

    def test_uncaught_lockheld_exits_75_not_traceback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def boom(args: argparse.Namespace) -> int:
            raise LockHeld(tmp_path / ".athenaeum.lock", {"pid": "42", "command": "athenaeum run"})

        monkeypatch.setattr(_cmd_run, "cmd_run", boom)
        rc = cli.main(["run", "--knowledge-root", str(tmp_path), "--dry-run"])
        assert rc == 75
        assert "command `athenaeum run`" in capsys.readouterr().err
