# SPDX-License-Identifier: Apache-2.0
"""Lock contention: holder naming, the scheduled run's wait, one exit code (athenaeum#3362)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import pytest

from athenaeum import _cmd_run, cli, librarian
from athenaeum._cli_shared import EXIT_LOCK_HELD, _acquire_or_exit
from athenaeum.run_settings import resolve_lock_timeout
from athenaeum.storage import filestore as store
from athenaeum.storage.filestore import holder_command, lease_holds_current_inode
from athenaeum.storage.runlock import LockHeld, RunLock, read_holder


@pytest.fixture(autouse=True)
def _registered_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    # What cli.main registers; set directly so a test that never calls main
    # still sees the real command table.
    monkeypatch.setattr(store, "_known_commands", frozenset(cli._SUBCOMMAND_LOADERS))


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
            ["athenaeum", "run", "--api-key=sk-secret", "--path", "/srv/kb", "tail-arg"]
        )
        assert text == "athenaeum run --api-key --path"
        assert len(holder_command(["athenaeum", "run", "--" + "x" * 500])) <= 120

    def test_unregistered_leading_words_are_not_recorded(self) -> None:
        text = holder_command(["python", "/srv/tool/script.py", "/srv/kb", "secret-token"])
        assert text == "python"

    def test_flag_before_subcommand_still_records_it(self) -> None:
        assert holder_command(["athenaeum", "--verbose", "run", "--wait", "5"]) == (
            "athenaeum run --verbose --wait"
        )

    def test_program_path_is_reduced_to_basename(self) -> None:
        assert holder_command(["/opt/venv/bin/athenaeum", "run"]) == "athenaeum run"

    def test_trailing_separator_takes_last_nonempty_component(self) -> None:
        assert holder_command(["/opt/tools/athenaeum/", "run"]) == "athenaeum run"

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["myapp", "-pS3cret!", "--token:abc123", "-Dkey=val"], "myapp -p --token -D"),
            (["athenaeum", "run", "-p/secret/path"], "athenaeum run -p"),
            (["athenaeum", "run", "-xVALUE"], "athenaeum run -x"),
            (["athenaeum", "run", "--name", "--secret"], "athenaeum run --name --secret"),
            (
                ["athenaeum", "run", "--key", "-----BEGIN PRIVATE KEY-----MIIabc"],
                "athenaeum run --key",
            ),
            (["athenaeum", "run", "--wait", "-5"], "athenaeum run --wait"),
            (["athenaeum", "recall", "--", "-my secret query", "run"], "athenaeum recall"),
            (["athenaeum", "run", "--", "--wait"], "athenaeum run"),
            (["athenaeum", "run", "--5x", "---z", "-"], "athenaeum run"),
        ],
    )
    def test_only_syntactically_valid_flag_names_are_recorded(
        self, argv: list[str], expected: str
    ) -> None:
        assert holder_command(argv) == expected

    def test_empty_registry_records_only_program_and_flags(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(store, "_known_commands", frozenset())
        assert holder_command(["athenaeum", "run", "--wait", "5"]) == "athenaeum --wait"

    @pytest.mark.parametrize("ch", ["‮", "⁦", "​", "‏", "⁩"])
    def test_bidi_and_zero_width_characters_are_neutralised(self, ch: str) -> None:
        text = holder_command([f"my{ch}app", "run"])
        assert ch not in text
        assert text == "my app run"

    def test_non_string_argv_element_is_skipped(self) -> None:
        assert holder_command(["athenaeum", 7, None, "run"]) == "athenaeum run"  # type: ignore[list-item]

    def test_holder_command_never_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(store, "_known_commands", 5)
        assert holder_command(["athenaeum", "run"]) == ""

    @pytest.mark.parametrize(
        "argv",
        [["pro\ud800g", "run"], ["athenaeum", 7, "run"]],
        ids=["surrogate", "non-string-element"],
    )
    def test_odd_argv_never_wedges_the_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[object]
    ) -> None:
        monkeypatch.setattr(sys, "argv", argv)
        first = RunLock(tmp_path).acquire()
        assert first.acquired
        first.heartbeat()
        first.release()
        second = RunLock(tmp_path).acquire()
        assert second.acquired
        second.release()

    @pytest.mark.parametrize(
        "sep", ["\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " "]
    )
    def test_line_separators_cannot_inject_a_record_line(self, sep: str) -> None:
        text = holder_command(["athenaeum", "run", f"--x{sep}pid: 1{sep}heartbeat: z"])
        assert len(text.splitlines()) == 1
        assert "\n" not in text

    def test_injected_separator_survives_a_real_lockfile_roundtrip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["athenaeum", "run", "--x\x85pid: 1 host: evil"])
        holder = RunLock(tmp_path).acquire()
        try:
            record = read_holder(tmp_path / ".athenaeum.lock")
        finally:
            holder.release()
        assert record is not None
        assert record["pid"] == str(os.getpid())
        assert record["host"] != "evil"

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
            # The holder still owns the inode now at the lock path: nothing
            # unlinked or replaced the lockfile (a fresh-heartbeat holder is
            # never broken by the wait).
            assert holder._fd is not None
            assert lease_holds_current_inode(holder._fd, tmp_path / ".athenaeum.lock")
        finally:
            holder.release()

    def test_progress_line_is_logged_while_waiting(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        holder = RunLock(tmp_path).acquire()
        now = [0.0]

        def fake_sleep(seconds: float) -> None:
            now[0] += 100.0

        try:
            with caplog.at_level("WARNING", logger="athenaeum.storage.runlock"):
                with pytest.raises(LockHeld):
                    RunLock(
                        tmp_path, wait=700, sleep=fake_sleep, monotonic=lambda: now[0]
                    ).acquire()
        finally:
            holder.release()
        text = [r.getMessage() for r in caplog.records]
        assert any("--wait 0" in m for m in text)
        assert sum("still waiting" in m for m in text) == 2  # at 300s and 600s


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

    def _spy_waits(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str]
    ) -> tuple[int, list[float]]:
        """Drive ``cli.main(argv)`` with the lock always refused; return (rc, waits seen)."""
        monkeypatch.delenv("ATHENAEUM_LOCK_TIMEOUT", raising=False)
        seen: list[float] = []
        real_init = RunLock.__init__

        def spy(self: RunLock, root: Path | str, **kwargs: object) -> None:
            seen.append(float(kwargs["wait"]))  # type: ignore[arg-type]
            real_init(self, root, **kwargs)  # type: ignore[arg-type]

        def refuse(self: RunLock) -> RunLock:
            raise LockHeld(self.lockfile, {"pid": "42"})

        monkeypatch.setattr(RunLock, "__init__", spy)
        monkeypatch.setattr(RunLock, "acquire", refuse)
        return cli.main(argv), seen

    def test_cli_run_waits_by_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rc, seen = self._spy_waits(
            monkeypatch, tmp_path, ["run", "--knowledge-root", str(tmp_path)]
        )
        assert rc == 75
        assert seen == [_cmd_run.RUN_DEFAULT_LOCK_WAIT_SECONDS]

    def test_cli_run_wait_flag_overrides_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        argv = ["run", "--knowledge-root", str(tmp_path), "--wait", "5"]
        rc, seen = self._spy_waits(monkeypatch, tmp_path, argv)
        assert rc == 75
        assert seen == [5.0]

    def test_cli_run_dry_run_takes_no_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(librarian, "run", lambda *a, **kwargs: 0)
        argv = ["run", "--knowledge-root", str(tmp_path), "--dry-run"]
        rc, seen = self._spy_waits(monkeypatch, tmp_path, argv)
        assert rc == 0
        assert seen == []

    def test_cli_reindex_stays_fail_fast(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "wiki").mkdir()
        rc, seen = self._spy_waits(monkeypatch, tmp_path, ["reindex", "--path", str(tmp_path)])
        assert rc == 75
        assert seen == [0.0]

    def test_ingest_lock_refusal_is_not_swallowed_into_exit_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refused(**kwargs: object) -> None:
            raise LockHeld(tmp_path / ".athenaeum.lock", {"pid": "42"})

        monkeypatch.setattr(librarian, "ingest", refused)
        rc = cli.main(["ingest", "--path", str(tmp_path)])
        assert rc == 75

    def test_other_commands_still_fail_fast_by_default(
        self, tmp_path: Path, store
    ) -> None:
        holder = RunLock(tmp_path).acquire()
        try:
            rc = _acquire_or_exit(store, argparse.Namespace(wait=None), None)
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
