# SPDX-License-Identifier: Apache-2.0
"""``athenaeum schedule install --interval`` (athenaeum#4163).

Every test works in a temporary home with the platform loader faked: no
``launchctl``, ``systemctl`` or ``crontab`` process is started and nothing is
written under the real home directory.
"""

from __future__ import annotations

import io
import json
import os
import plistlib
import shlex
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from athenaeum import doctor, schedule, schedule_interval
from athenaeum.cli import main as cli_main
from athenaeum.storage import StorageFacade, facade_for, load_config

SECRET = "sk-test-do-not-write"
BACKENDS = ("launchd", "systemd", "cron")


@dataclass
class FakeLoader:
    calls: list[list[str]] = field(default_factory=list)
    crontab_body: str | None = None
    #: Exit code of the "is it loaded" queries.
    loaded_rc: int = 0

    def __call__(self, argv: list[str], input_text: str | None = None) -> schedule.LoaderResult:
        self.calls.append(argv)
        if argv[:2] == ["crontab", "-l"]:
            if self.crontab_body is None:
                return schedule.LoaderResult(1, "", "no crontab for user\n")
            return schedule.LoaderResult(0, self.crontab_body, "")
        if argv[:2] == ["crontab", "-r"]:
            self.crontab_body = None
        elif argv[:1] == ["crontab"]:
            self.crontab_body = input_text or ""
        if argv[:2] == ["launchctl", "list"] or "is-active" in argv:
            return schedule.LoaderResult(self.loaded_rc, "", "")
        return schedule.LoaderResult(0, "", "")


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "ATHENAEUM_LLM_PROVIDER",
        "ANTHROPIC_API_KEY",
        "ATHENAEUM_MAX_RUNTIME",
    ):
        monkeypatch.delenv(name, raising=False)
    # The CLI's own default, so no test can read the real cache directory.
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))


@pytest.fixture
def loader(monkeypatch: pytest.MonkeyPatch) -> FakeLoader:
    fake = FakeLoader()
    # Also the default, so a CLI call can never reach a real loader.
    monkeypatch.setattr(schedule, "_default_loader", fake)
    return fake


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "knowledge"
    (path / "raw" / "sessions").mkdir(parents=True)
    (path / "wiki").mkdir()
    return path


@pytest.fixture
def store(root: Path) -> Iterator[StorageFacade]:
    yield facade_for(root, load_config(root))


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _install(
    store: StorageFacade, home: Path, loader: FakeLoader, backend: str, **kwargs: Any
) -> schedule_interval.InstallResult:
    return schedule_interval.install(
        store,
        home=home,
        loader=loader,
        platform_override=backend,
        athenaeum_bin=home.parent / "venv" / "bin" / "athenaeum",
        cache_dir=home.parent / "cache",
        **kwargs,
    )


def _generated_text(home: Path, loader: FakeLoader) -> str:
    files = [p.read_text(encoding="utf-8") for p in sorted(home.rglob("*")) if p.is_file()]
    return "\n".join([*files, loader.crontab_body or ""])


def _argv(home: Path, loader: FakeLoader, backend: str) -> list[str]:
    """The command the generated unit runs, without the program path."""
    if backend == "launchd":
        path = home / "Library" / "LaunchAgents" / "com.athenaeum.ingest.plist"
        return plistlib.loads(path.read_bytes())["ProgramArguments"][1:]
    if backend == "systemd":
        unit = home / ".config" / "systemd" / "user" / "athenaeum-ingest.service"
        line = next(
            x for x in unit.read_text().splitlines() if x.startswith("ExecStart=")
        )
        return shlex.split(line.removeprefix("ExecStart="))[1:]
    words = shlex.split(loader.crontab_body or "", comments=True)
    start = next(i for i, w in enumerate(words) if w.endswith("/athenaeum"))
    return words[start + 1 : words.index(">>")]


def _cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


class TestUnits:
    @pytest.mark.parametrize("backend", BACKENDS)
    def test_unit_is_only_the_command_line_and_holds_no_secret(
        self,
        backend: str,
        store: StorageFacade,
        home: Path,
        loader: FakeLoader,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
        script = _script(tmp_path / "print-key", f"echo {SECRET}")

        _install(store, home, loader, backend, key_command=f"{script} --field x")

        text = _generated_text(home, loader)
        assert "import athenaeum" not in text
        assert "from athenaeum" not in text
        assert SECRET not in text
        assert str(script) in text
        argv = _argv(home, loader, backend)
        assert argv[:2] == ["ingest", "--if-triggered"]
        assert argv[argv.index("--key-command") + 1] == f"{script} --field x"

    @pytest.mark.parametrize("backend", BACKENDS)
    def test_the_generated_command_is_accepted_by_the_cli(
        self,
        backend: str,
        store: StorageFacade,
        home: Path,
        loader: FakeLoader,
        tmp_path: Path,
    ) -> None:
        """athenaeum#4161: renaming a flag the unit depends on fails here."""
        script = _script(tmp_path / "print-key", f"echo {SECRET}")
        _install(store, home, loader, backend, key_command=str(script))
        from athenaeum._cmd_index import _record_ingest_trigger_completion

        _record_ingest_trigger_completion(tmp_path / "cache")
        argv = _argv(home, loader, backend)

        rc, out, err = _cli([*argv, "--cache-dir", str(tmp_path / "cache")])

        assert rc == 0, err
        assert json.loads(out)["trigger"] == "none"

    def test_interval_defaults_to_thirty_minutes_and_is_configurable(
        self, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        plist = home / "Library" / "LaunchAgents" / "com.athenaeum.ingest.plist"
        timer = home / ".config" / "systemd" / "user" / "athenaeum-ingest.timer"
        key = {"key_command": "true"}

        _install(store, home, loader, "launchd", **key)
        assert plistlib.loads(plist.read_bytes())["StartInterval"] == 1800
        _install(store, home, loader, "launchd", every_minutes=10, **key)
        assert plistlib.loads(plist.read_bytes())["StartInterval"] == 600
        _install(store, home, loader, "systemd", every_minutes=45, **key)
        assert "OnUnitActiveSec=45min" in timer.read_text()
        assert not plist.exists()  # the backend changed: the old unit is gone
        _install(store, home, loader, "cron", every_minutes=120, **key)
        assert loader.crontab_body is not None
        assert loader.crontab_body.startswith("0 */2 * * * ")
        assert not timer.exists()

    def test_cron_refuses_an_interval_it_cannot_space_evenly(
        self, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        with pytest.raises(schedule_interval.IntervalScheduleError, match="cron"):
            _install(store, home, loader, "cron", every_minutes=45, key_command="true")
        assert not list(home.rglob("*"))

    @pytest.mark.parametrize("backend", BACKENDS)
    def test_custom_name(
        self, backend: str, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        result = _install(store, home, loader, backend, name="org.example.tick",
                          key_command="true")

        assert result.name == "org.example.tick"
        assert "org.example.tick" in _generated_text(home, loader)
        assert all("org.example.tick" in p.name for p in result.paths)

    @pytest.mark.parametrize(
        "name", ["../escape", "a b", ".hidden", "-x", "com.athenaeum.run", "athenaeum-run",
                 "athenaeum-schedule-managed"]
    )
    def test_unsafe_or_reserved_name_is_refused(
        self, name: str, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        with pytest.raises(schedule_interval.IntervalScheduleError):
            _install(store, home, loader, "launchd", name=name, key_command="true")
        assert not loader.calls

    def test_shell_key_command_is_refused(
        self, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        with pytest.raises(schedule_interval.IntervalScheduleError, match="script"):
            _install(store, home, loader, "launchd", key_command="sh -c 'echo x'")

    def test_systemd_dollar_is_literal(self, tmp_path: Path) -> None:
        text = schedule_interval.generate_systemd_service(
            ["/bin/athenaeum", "--key-command", "/bin/get $X"], {}, log_path=tmp_path
        )
        assert '"/bin/get $$X"' in text

    def test_cron_percent_is_escaped(self, tmp_path: Path) -> None:
        line = schedule_interval.generate_cron_line(
            "n", ["/bin/a", "50%"], {}, every_minutes=30, log_path=tmp_path / "log"
        )
        assert r"50\%" in line


class TestKeySourceAtInstall:
    def test_cached_key_is_read_by_the_tick_not_embedded(
        self, store: StorageFacade, home: Path, loader: FakeLoader, tmp_path: Path
    ) -> None:
        (tmp_path / "cache").mkdir()
        (tmp_path / "cache" / "config.env").write_text(f"ANTHROPIC_API_KEY={SECRET}\n")

        result = _install(store, home, loader, "launchd")

        assert not result.key_embedded
        assert SECRET not in _generated_text(home, loader)
        assert "--key-from-cache" in _argv(home, loader, "launchd")

    def test_key_only_in_the_installers_environment_is_embedded_owner_only(
        self,
        store: StorageFacade,
        home: Path,
        loader: FakeLoader,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)

        result = _install(store, home, loader, "launchd")

        assert result.key_embedded
        assert result.paths[0].stat().st_mode & 0o077 == 0

    def test_no_key_source_writes_nothing(
        self, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        with pytest.raises(schedule.NoKeySourceError):
            _install(store, home, loader, "launchd")
        assert not list(home.rglob("*"))


class _Result:
    exit_code = 0
    did_work = True
    poll_only = False
    file_outcomes = None
    without_queue = None

    def summary(self) -> dict[str, object]:
        return {"command": "ingest"}


class TestTick:
    """The command a unit runs, with a key command that leaves a mark when consulted."""

    def _tick(
        self, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, fire: bool
    ) -> tuple[int, str, list[str | None]]:
        from athenaeum import librarian
        from athenaeum._cmd_index import _record_ingest_trigger_completion

        seen: list[str | None] = []
        monkeypatch.setattr(
            librarian,
            "ingest",
            lambda **_: seen.append(os.environ.get("ANTHROPIC_API_KEY")) or _Result(),
        )
        cache = tmp_path / "cache"
        _record_ingest_trigger_completion(cache)
        if fire:
            (root / "athenaeum.yaml").write_text(
                "librarian:\n  reasoning_triggers:\n    backlog_files: 1\n"
            )
            (root / "raw" / "sessions" / "20260101T000000Z-aaaaaaaa.md").write_text("n\n")
        script = _script(
            tmp_path / "print-key", f"touch {tmp_path / 'consulted'}\necho {SECRET}"
        )
        rc, _out, err = _cli(
            ["ingest", "--if-triggered", "--path", str(root), "--cache-dir", str(cache),
             "--key-command", str(script)]
        )
        return rc, err, seen

    def test_no_fire_never_consults_the_key_source(
        self, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rc, err, seen = self._tick(root, tmp_path, monkeypatch, fire=False)

        assert rc == 0, err
        assert not (tmp_path / "consulted").exists()
        assert seen == []

    def test_a_fire_consults_it_and_runs_the_ingest(
        self, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rc, err, seen = self._tick(root, tmp_path, monkeypatch, fire=True)

        assert rc == 0, err
        assert (tmp_path / "consulted").exists()
        assert seen == [SECRET]
        exported = "ANTHROPIC_API_KEY" in os.environ
        assert not exported

    @pytest.mark.parametrize("fire", [False, True])
    def test_cached_key_source_is_read_only_on_a_fire(
        self, fire: bool, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no cached key at all, only a tick that fires can notice."""
        from athenaeum import librarian
        from athenaeum._cmd_index import _record_ingest_trigger_completion

        monkeypatch.setattr(librarian, "ingest", lambda **_: _Result())
        _record_ingest_trigger_completion(tmp_path / "cache")
        if fire:
            (root / "athenaeum.yaml").write_text(
                "librarian:\n  reasoning_triggers:\n    backlog_files: 1\n"
            )
            (root / "raw" / "sessions" / "20260101T000000Z-aaaaaaaa.md").write_text("n\n")

        rc, _out, err = _cli(
            ["ingest", "--if-triggered", "--path", str(root), "--cache-dir",
             str(tmp_path / "cache"), "--key-from-cache"]
        )

        assert rc == (1 if fire else 0), err
        assert ("no ANTHROPIC_API_KEY" in err) is fire

    def test_failing_key_command_reports_and_exits_nonzero(
        self, root: Path, tmp_path: Path
    ) -> None:
        (root / "athenaeum.yaml").write_text(
            "librarian:\n  reasoning_triggers:\n    backlog_files: 1\n"
        )
        (root / "raw" / "sessions" / "20260101T000000Z-aaaaaaaa.md").write_text("n\n")
        script = _script(tmp_path / "k", f"echo {SECRET}\necho vault is locked >&2\nexit 3")

        rc, out, err = _cli(
            ["ingest", "--if-triggered", "--path", str(root), "--cache-dir",
             str(tmp_path / "cache"), "--key-command", str(script)]
        )

        assert rc == 1
        assert "vault is locked" in err
        assert SECRET not in out + err

    def test_key_flags_require_if_triggered(self, root: Path) -> None:
        rc, _out, err = _cli(["ingest", "--path", str(root), "--key-from-cache"])
        assert rc == 1
        assert "--if-triggered" in err


class TestRemoveAndDoctor:
    @pytest.mark.parametrize("backend", BACKENDS)
    def test_remove_leaves_nothing_behind(
        self, backend: str, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        _install(store, home, loader, backend, name="custom-tick", key_command="true")
        log = home / (
            "Library/Logs/athenaeum-ingest.log"
            if backend == "launchd"
            else ".local/state/athenaeum/schedule-interval.log"
        )
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("tick\n")

        result = schedule_interval.remove(home=home, loader=loader)

        assert result is not None and result.had_schedule
        assert [p for p in home.rglob("*") if p.is_file()] == []
        assert loader.crontab_body is None
        assert schedule_interval.remove(home=home, loader=loader) is None

    @pytest.mark.parametrize("first", ["nightly", "interval"])
    def test_cron_units_do_not_disturb_each_other(
        self,
        first: str,
        store: StorageFacade,
        home: Path,
        loader: FakeLoader,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)

        def nightly() -> None:
            schedule.install(store, home=home, loader=loader, platform_override="cron")

        def interval() -> None:
            _install(store, home, loader, "cron")

        steps = (nightly, interval) if first == "nightly" else (interval, nightly)
        for step in (*steps, *steps):  # reinstalling each keeps exactly one line each
            step()
        assert len((loader.crontab_body or "").splitlines()) == 2

        remove_first = (
            (lambda: schedule.remove(home=home, loader=loader, platform_override="cron"))
            if first == "nightly"
            else (lambda: schedule_interval.remove(home=home, loader=loader))
        )
        remove_first()
        assert len((loader.crontab_body or "").splitlines()) == 1
        schedule.remove(home=home, loader=loader, platform_override="cron")
        schedule_interval.remove(home=home, loader=loader)
        assert loader.crontab_body is None

    def test_cli_install_is_explicit_and_remove_takes_both(
        self,
        root: Path,
        home: Path,
        loader: FakeLoader,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
        agents = home / "Library" / "LaunchAgents"
        common = ["--home", str(home), "--backend", "launchd"]
        install = ["schedule", "install", "--path", str(root), *common]

        assert _cli(install)[0] == 0
        assert [p.name for p in agents.iterdir()] == ["com.athenaeum.run.plist"]
        nightly = (agents / "com.athenaeum.run.plist").read_bytes()
        assert _cli([*install, "--interval"])[0] == 0
        assert (agents / "com.athenaeum.run.plist").read_bytes() == nightly
        assert len(list(agents.iterdir())) == 2
        assert _cli(["schedule", "remove", *common])[0] == 0
        assert list(agents.iterdir()) == []

    def test_cli_remove_interval_only(
        self, root: Path, home: Path, loader: FakeLoader, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
        common = ["--home", str(home), "--backend", "launchd"]
        _cli(["schedule", "install", "--path", str(root), *common])
        _cli(["schedule", "install", "--interval", "--path", str(root), *common])

        assert _cli(["schedule", "remove", "--interval", *common])[0] == 0

        agents = home / "Library" / "LaunchAgents"
        assert [p.name for p in agents.iterdir()] == ["com.athenaeum.run.plist"]

    @pytest.mark.parametrize(
        "flags", [["--every-minutes", "5"], ["--interval", "--hour", "5"]]
    )
    def test_cli_refuses_flags_of_the_other_unit(
        self, flags: list[str], root: Path, home: Path, loader: FakeLoader
    ) -> None:
        rc, _out, err = _cli(
            ["schedule", "install", "--path", str(root), "--home", str(home), *flags]
        )
        assert rc == 1
        assert flags[-2] in err
        assert not loader.calls

    @pytest.mark.parametrize("backend", BACKENDS)
    def test_doctor_reports_installed_and_loaded(
        self, backend: str, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        before = doctor.check_interval_schedule_state(home=home, loader=loader)
        assert (before.status, before.detail) == ("ok", "not installed")
        assert not loader.calls

        _install(store, home, loader, backend, key_command="true")
        after = doctor.check_interval_schedule_state(home=home, loader=loader)
        assert after.status == "ok"
        assert "installed and loaded" in after.detail

        if backend == "cron":
            loader.crontab_body = ""
        loader.loaded_rc = 1
        unloaded = doctor.check_interval_schedule_state(home=home, loader=loader)
        assert unloaded.status == "warn"


class TestForeignUnit:
    """A unit this module did not install is neither overwritten nor removed."""

    FILES = {
        "launchd": "Library/LaunchAgents/com.example.tick.plist",
        "systemd": ".config/systemd/user/com.example.tick.timer",
    }

    @pytest.mark.parametrize("backend", ["launchd", "systemd"])
    def test_install_refuses_and_names_the_file(
        self, backend: str, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        foreign = home / self.FILES[backend]
        foreign.parent.mkdir(parents=True)
        foreign.write_text("mine\n")

        with pytest.raises(schedule_interval.IntervalScheduleError, match=foreign.name):
            _install(store, home, loader, backend, name="com.example.tick", key_command="true")

        assert foreign.read_text() == "mine\n"
        assert not loader.calls
        assert schedule_interval.remove(home=home, loader=loader) is None
        assert foreign.exists()

    @pytest.mark.parametrize("backend", ["launchd", "systemd"])
    def test_reinstall_over_our_own_unit_works(
        self, backend: str, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        for minutes in (30, 10):
            result = _install(
                store, home, loader, backend, every_minutes=minutes,
                name="com.example.tick", key_command="true",
            )
        assert result.loader_returncode == 0
        assert (home / self.FILES[backend]).is_file()


class TestLockSharing:
    @pytest.mark.parametrize("backend", BACKENDS)
    def test_tick_never_waits_and_carries_a_deadline(
        self, backend: str, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        _install(store, home, loader, backend, key_command="true")

        argv = _argv(home, loader, backend)
        assert argv[argv.index("--wait") + 1] == "0"
        if backend == "launchd":
            path = home / "Library" / "LaunchAgents" / "com.athenaeum.ingest.plist"
            env = plistlib.loads(path.read_bytes())["EnvironmentVariables"]
            assert env["ATHENAEUM_MAX_RUNTIME"] == "2700"
        elif backend == "systemd":
            unit = home / ".config" / "systemd" / "user" / "athenaeum-ingest.service"
            lines = unit.read_text().splitlines()
            assert "Environment=ATHENAEUM_MAX_RUNTIME=2700" in lines
            assert "SuccessExitStatus=75" in lines
        else:
            assert " ATHENAEUM_MAX_RUNTIME=2700 " in (loader.crontab_body or "")


OTHER_LINES = "MAILTO=someone@example.com\n# a comment\n\n5 4 * * *  /usr/bin/other --x  \n"


class TestExistingCrontab:
    @pytest.mark.parametrize("unit", ["nightly", "interval"])
    def test_other_lines_are_byte_identical_after_install_and_remove(
        self,
        unit: str,
        store: StorageFacade,
        home: Path,
        loader: FakeLoader,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
        loader.crontab_body = OTHER_LINES
        if unit == "nightly":
            schedule.install(store, home=home, loader=loader, platform_override="cron")
        else:
            _install(store, home, loader, "cron")

        assert loader.crontab_body.startswith(OTHER_LINES)
        assert loader.crontab_body.count("\n") == OTHER_LINES.count("\n") + 1

        if unit == "nightly":
            schedule.remove(home=home, loader=loader, platform_override="cron")
        else:
            schedule_interval.remove(home=home, loader=loader)
        assert loader.crontab_body == OTHER_LINES

    @pytest.mark.parametrize("unit", ["nightly", "interval"])
    def test_unreadable_crontab_aborts_the_install(
        self,
        unit: str,
        store: StorageFacade,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
        calls: list[list[str]] = []

        def denied(argv: list[str], input_text: str | None = None) -> schedule.LoaderResult:
            calls.append(argv)
            return schedule.LoaderResult(1, "", "crontab: permission denied\n")

        with pytest.raises(schedule.CrontabReadError, match="permission denied"):
            if unit == "nightly":
                schedule.install(store, home=home, loader=denied, platform_override="cron")
            else:
                _install(store, home, denied, "cron")  # type: ignore[arg-type]

        assert calls == [["crontab", "-l"]]
        assert not [p for p in home.rglob("*") if p.is_file()]


class TestUnreadableRecord:
    def test_remove_reports_it_and_exits_nonzero(
        self, store: StorageFacade, home: Path, loader: FakeLoader
    ) -> None:
        result = _install(store, home, loader, "launchd", key_command="true")
        record = home / ".local" / "state" / "athenaeum" / "schedule-interval.json"
        record.write_text("{not json")

        rc, out, err = _cli(
            ["schedule", "remove", "--interval", "--home", str(home), "--backend", "launchd"]
        )

        assert rc == 1
        assert str(record.name) in err
        assert "no interval schedule" not in out
        assert result.paths[0].exists()
        assert doctor.check_interval_schedule_state(home=home, loader=loader).status == "warn"


class TestKeyCommandOutput:
    def test_more_than_one_line_is_refused_without_quoting_it(self, tmp_path: Path) -> None:
        script = _script(tmp_path / "k", f"echo {SECRET}\necho second-line")

        with pytest.raises(schedule_interval.KeyResolutionError) as caught:
            schedule_interval.resolve_tick_key(None, str(script))

        assert str(caught.value) == "key command must print exactly one line"

    def test_blank_lines_around_the_key_are_allowed(self, tmp_path: Path) -> None:
        script = _script(tmp_path / "k", f"echo\necho {SECRET}\necho")

        assert schedule_interval.resolve_tick_key(None, str(script)) == SECRET


def test_the_suite_cannot_reach_the_real_scheduler_or_home() -> None:
    """The autouse ``_isolate_home`` fixture: a doctor run with no ``home`` and a
    scheduler call with no fake are both contained."""
    assert doctor.check_interval_schedule_state().detail == "not installed"
    with pytest.raises(AssertionError, match="real platform scheduler"):
        schedule._default_loader(["launchctl", "list", "x"])
