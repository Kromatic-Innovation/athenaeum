# SPDX-License-Identifier: Apache-2.0
"""``athenaeum schedule install``/``remove`` (issue athenaeum#2304).

Covers every acceptance criterion:

- AC1: ``install`` generates the platform's unit with absolute paths and
  the key source handled, and invokes the platform loader; ``remove``
  unloads it and deletes everything ``install`` wrote. Every test here
  runs against a TEMPORARY home directory
  (:func:`athenaeum.schedule.install`'s ``home=`` injection) with the
  platform loader mocked (``launchctl``/``systemctl``/``crontab`` never
  actually invoked) -- host verification of a real scheduled tick is
  athenaeum#2366, out of scope here.
- AC2: the generated unit runs ``athenaeum run`` with an environment that
  resolves the key source without a login shell, asserted directly on the
  generated file CONTENTS for each platform.
- AC3 (counter-example): with no key source available, ``install`` refuses
  (raises :class:`athenaeum.schedule.NoKeySourceError` / CLI exit 1) and
  says why, writing nothing, instead of installing a schedule that would
  fail every night.
- AC4: ``athenaeum doctor`` reports both the scheduled and the unscheduled
  states (see ``tests/test_doctor.py``'s own ``schedule`` check tests for
  the doctor-level half of this).

Every fixture path is ``tmp_path``-derived (public-safe-lint: no home-
directory literals), and no fixture command references a real GitHub issue
number.
"""

from __future__ import annotations

import io
import plistlib
import shlex
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from athenaeum import schedule
from athenaeum.cli import main as cli_main


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def _pin_llm_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test here resolves the GLOBAL provider chain
    (:func:`athenaeum.provider.resolve_provider`) -- delete the env override
    unconditionally so an ambient ``ATHENAEUM_LLM_PROVIDER`` on the runner
    can't silently substitute for a test's own yaml/env setup (same hazard
    ``tests/test_doctor.py``'s ``_pin_llm_provider_env`` documents)."""
    monkeypatch.delenv("ATHENAEUM_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ATHENAEUM_CLAUDE_CLI_BIN", raising=False)


@dataclass
class FakeLoader:
    """Records every call and returns a configurable result (default: a
    clean success), so no real ``launchctl``/``systemctl``/``crontab``
    process is ever spawned."""

    calls: list[tuple[list[str], str | None]] = field(default_factory=list)
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""
    #: ``None`` models "the user has no crontab" (``crontab -l`` exits 1).
    crontab_body: str | None = ""

    def __call__(self, argv: list[str], input_text: str | None = None) -> schedule.LoaderResult:
        self.calls.append((argv, input_text))
        if argv[:2] == ["crontab", "-l"]:
            if self.crontab_body is None:
                return schedule.LoaderResult(1, "", "no crontab for user\n")
            return schedule.LoaderResult(0, self.crontab_body, "")
        if argv[:2] == ["crontab", "-r"]:
            self.crontab_body = None
            return schedule.LoaderResult(0, "", "")
        if argv[:1] == ["crontab"]:
            # `crontab -` -- record the new body as the current one.
            self.crontab_body = input_text or ""
            return schedule.LoaderResult(self.returncode, self.stdout, self.stderr)
        return schedule.LoaderResult(self.returncode, self.stdout, self.stderr)


# ---------------------------------------------------------------------------
# detect_platform (AC1)
# ---------------------------------------------------------------------------


class TestDetectPlatform:
    def test_darwin_is_launchd(self) -> None:
        assert schedule.detect_platform(system="Darwin") == "launchd"

    def test_linux_with_systemctl_is_systemd(self) -> None:
        assert (
            schedule.detect_platform(system="Linux", systemctl_available=True) == "systemd"
        )

    def test_linux_without_systemctl_is_cron(self) -> None:
        assert schedule.detect_platform(system="Linux", systemctl_available=False) == "cron"

    def test_windows_is_unsupported(self) -> None:
        with pytest.raises(schedule.UnsupportedPlatformError):
            schedule.detect_platform(system="Windows")


# ---------------------------------------------------------------------------
# resolve_key_source (AC2 success paths + AC3 counter-example)
# ---------------------------------------------------------------------------


class TestResolveKeySource:
    def test_api_key_from_process_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-env")
        source = schedule.resolve_key_source(None, tmp_path / "cache")
        assert source.kind == "api_key"
        assert source.env == {"ANTHROPIC_API_KEY": "sk-test-env"}

    def test_api_key_from_cached_config_env(self, tmp_path: Path) -> None:
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        (cache_dir / "config.env").write_text("ANTHROPIC_API_KEY=sk-cached\n", encoding="utf-8")
        source = schedule.resolve_key_source(None, cache_dir)
        assert source.kind == "api_key"
        assert source.env == {"ANTHROPIC_API_KEY": "sk-cached"}

    def test_claude_cli_provider_with_binary_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_bin = tmp_path / "claude"
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        fake_bin.chmod(0o755)
        monkeypatch.setenv("ATHENAEUM_CLAUDE_CLI_BIN", str(fake_bin))
        config = {"llm": {"provider": "claude-cli"}}
        source = schedule.resolve_key_source(config, tmp_path / "cache")
        assert source.kind == "claude_cli"
        assert source.env == {"ATHENAEUM_CLAUDE_CLI_BIN": str(fake_bin.resolve())}

    def test_no_key_source_refuses(self, tmp_path: Path) -> None:
        """AC3 counter-example: no env key, no cached config.env, default
        `api` provider -- install must refuse, not schedule a job that
        fails every night."""
        with pytest.raises(schedule.NoKeySourceError, match="no key source"):
            schedule.resolve_key_source(None, tmp_path / "cache")

    def test_claude_cli_provider_with_missing_binary_refuses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Force a miss regardless of whether a real `claude` happens to be
        # on this test runner's own PATH (this container's harness IS
        # Claude Code, so it usually is).
        monkeypatch.setenv("ATHENAEUM_CLAUDE_CLI_BIN", str(tmp_path / "no-such-claude-binary"))
        config = {"llm": {"provider": "claude-cli"}}
        with pytest.raises(schedule.NoKeySourceError, match="claude-cli"):
            schedule.resolve_key_source(config, tmp_path / "cache")

    def test_invalid_provider_refuses(self, tmp_path: Path) -> None:
        config = {"llm": {"provider": "not-a-real-provider"}}
        with pytest.raises(schedule.NoKeySourceError):
            schedule.resolve_key_source(config, tmp_path / "cache")


# ---------------------------------------------------------------------------
# Generator content (AC2): absolute paths + key source embedded, per platform.
# ---------------------------------------------------------------------------


class TestGenerators:
    def test_launchd_plist_has_absolute_paths_and_key(self, tmp_path: Path) -> None:
        bin_path = tmp_path / "venv" / "bin" / "athenaeum"
        knowledge_root = tmp_path / "knowledge"
        log_path = tmp_path / "log"
        key_source = schedule.KeySource(kind="api_key", env={"ANTHROPIC_API_KEY": "sk-abc"})
        content = _generate(schedule.generate_launchd_plist,
            bin_path, knowledge_root, key_source, hour=3, minute=0, log_path=log_path
        )
        assert str(bin_path) in content
        assert str(knowledge_root) in content
        assert "<key>ANTHROPIC_API_KEY</key>" in content
        assert "<string>sk-abc</string>" in content
        assert "<key>Label</key>" in content
        assert schedule.LAUNCHD_LABEL in content

    def test_launchd_plist_claude_cli_env(self, tmp_path: Path) -> None:
        key_source = schedule.KeySource(
            kind="claude_cli", env={"ATHENAEUM_CLAUDE_CLI_BIN": "/abs/path/claude"}
        )
        content = _generate(schedule.generate_launchd_plist,
            tmp_path / "athenaeum", tmp_path / "knowledge", key_source, hour=3, minute=0,
            log_path=tmp_path / "log",
        )
        assert "<key>ATHENAEUM_CLAUDE_CLI_BIN</key>" in content
        assert "<string>/abs/path/claude</string>" in content
        assert "ANTHROPIC_API_KEY" not in content

    def test_systemd_service_has_absolute_paths_and_key(self, tmp_path: Path) -> None:
        bin_path = tmp_path / "bin" / "athenaeum"
        knowledge_root = tmp_path / "knowledge"
        key_source = schedule.KeySource(kind="api_key", env={"ANTHROPIC_API_KEY": "sk-abc"})
        content = _generate(schedule.generate_systemd_service,
            bin_path, knowledge_root, key_source, log_path=tmp_path / "log"
        )
        assert f"ExecStart={bin_path} run --path {knowledge_root}" in content
        assert "Environment=ANTHROPIC_API_KEY=sk-abc" in content

    def test_systemd_timer_calendar(self) -> None:
        content = schedule.generate_systemd_timer(hour=4, minute=30)
        assert "OnCalendar=*-*-* 04:30:00" in content

    def test_cron_line_has_absolute_paths_and_key(self, tmp_path: Path) -> None:
        bin_path = tmp_path / "bin" / "athenaeum"
        knowledge_root = tmp_path / "knowledge"
        key_source = schedule.KeySource(kind="api_key", env={"ANTHROPIC_API_KEY": "sk-abc"})
        line = _generate(schedule.generate_cron_line,
            bin_path, knowledge_root, key_source, hour=3, minute=0, log_path=tmp_path / "log"
        )
        assert line.startswith("0 3 * * * ANTHROPIC_API_KEY=sk-abc ")
        assert str(bin_path) in line
        assert str(knowledge_root) in line
        assert line.endswith(f"# {schedule.CRON_TAG}")

    # -----------------------------------------------------------------
    # Review-response regression tests (athenaeum#2408 review, MEDIUM):
    # every interpolated path/env value must be quoted -- the PLATFORM-
    # CORRECT way for each generator, not one blanket rule pasted across
    # all three (a cron line is shell; a systemd unit is not; a launchd
    # plist's XML argv array needs no quoting at all).
    # -----------------------------------------------------------------

    def test_systemd_execstart_and_environment_are_quoted_for_a_space(
        self, tmp_path: Path
    ) -> None:
        bin_path = tmp_path / "ath env" / "bin" / "athenaeum"
        knowledge_root = tmp_path / "know ledge" / "root"
        key_source = schedule.KeySource(
            kind="api_key", env={"ANTHROPIC_API_KEY": "sk abc with space"}
        )
        content = _generate(schedule.generate_systemd_service,
            bin_path, knowledge_root, key_source, log_path=tmp_path / "log"
        )
        # ExecStart=/Environment= are word-split by systemd's own "Command
        # Lines" syntax (systemd.service(5)) -- a bare space in either path
        # would otherwise split it into two wrong argv words.
        assert f'ExecStart="{bin_path}" run --path "{knowledge_root}"' in content
        # Per systemd.exec(5) `Environment=`: quoting wraps the WHOLE
        # `NAME=value` assignment, not just the value -- a quote mark may
        # only open an item at the item's own start.
        assert 'Environment="ANTHROPIC_API_KEY=sk abc with space"' in content

    def test_systemd_standard_output_is_left_unquoted(self, tmp_path: Path) -> None:
        """`StandardOutput=append:PATH` takes the ENTIRE rest of the line
        verbatim as a single path (systemd.exec(5)) -- unlike `ExecStart=`/
        `Environment=` above, this setting is never word-split, so quoting
        it would instead put literal quote characters INTO the path."""
        log_path = tmp_path / "log dir" / "schedule-run.log"
        key_source = schedule.KeySource(kind="api_key", env={"ANTHROPIC_API_KEY": "sk-abc"})
        content = _generate(schedule.generate_systemd_service,
            tmp_path / "bin" / "athenaeum", tmp_path / "knowledge", key_source, log_path=log_path
        )
        assert f"StandardOutput=append:{log_path}\n" in content
        assert f"StandardError=append:{log_path}\n" in content

    def test_cron_line_round_trips_through_shell_quoting(self, tmp_path: Path) -> None:
        bin_path = tmp_path / "ath env" / "bin" / "athenaeum"
        knowledge_root = tmp_path / "know ledge" / "root"
        log_path = tmp_path / "log dir" / "schedule-run.log"
        key_source = schedule.KeySource(
            kind="api_key", env={"ANTHROPIC_API_KEY": "sk abc with space"}
        )
        line = _generate(schedule.generate_cron_line,
            bin_path, knowledge_root, key_source, hour=3, minute=0, log_path=log_path
        )
        # cron hands this whole line to `/bin/sh`, so POSIX shell quoting
        # applies -- a round trip through `shlex` (the same quoting
        # grammar) must recover every path/value as ONE token each, never
        # split at the embedded space.
        tokens = shlex.split(line.rsplit("#", 1)[0])
        assert "ANTHROPIC_API_KEY=sk abc with space" in tokens
        assert str(bin_path) in tokens
        assert str(knowledge_root) in tokens
        assert str(log_path) in tokens

    def test_launchd_plist_survives_a_space_in_every_path(self, tmp_path: Path) -> None:
        """Confirms (per Finding athenaeum#2408 review, MEDIUM) that the
        launchd generator is ALREADY immune to spaces, unlike the systemd/
        cron generators above: each `ProgramArguments` entry is its own
        XML `<string>` element, so there is no line-oriented word-splitting
        for a space to break.

        Parses the plist VERBATIM, with nothing stripped, so that this
        test also pins the generated document being well-formed XML. An
        earlier revision of this test filtered the leading comment line out
        before parsing, which hid a real defect: the generated comment body
        contained a literal `--`, which XML forbids and which plistlib (and
        launchd's own parser) reject outright, so every generated macOS unit
        would have been unloadable.
        """
        bin_path = tmp_path / "ath env" / "bin" / "athenaeum"
        knowledge_root = tmp_path / "know ledge" / "root"
        key_source = schedule.KeySource(kind="api_key", env={"ANTHROPIC_API_KEY": "sk-abc"})
        content = _generate(schedule.generate_launchd_plist,
            bin_path, knowledge_root, key_source, hour=3, minute=0, log_path=tmp_path / "log"
        )
        data = plistlib.loads(content.encode("utf-8"))
        assert data["ProgramArguments"] == [
            str(bin_path),
            "run",
            "--path",
            str(knowledge_root),
        ]


# ---------------------------------------------------------------------------
# install() / remove() / status() -- per platform, loader mocked (AC1).
# ---------------------------------------------------------------------------


def _systemd_paths(home_dir: Path) -> tuple[Path, Path]:
    unit_dir = home_dir / ".config" / "systemd" / "user"
    service = unit_dir / f"{schedule.SYSTEMD_UNIT_NAME}.service"
    timer = unit_dir / f"{schedule.SYSTEMD_UNIT_NAME}.timer"
    return service, timer


@pytest.fixture
def home(tmp_path: Path) -> Path:
    d = tmp_path / "home"
    d.mkdir()
    return d


@contextmanager
def _store_over(root: Path) -> Iterator[Any]:
    """A files-backed store over *root*: the ``store`` fixture's recipe, for another root."""
    from athenaeum import storage
    from athenaeum.request_context import RequestContext

    root.mkdir(parents=True, exist_ok=True)
    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade({"storage": {"history": "none"}}, root, create=True)
        try:
            yield facade
        finally:
            close = getattr(facade, "close", None)
            if callable(close):
                close()


def _generate(
    generator: Any, bin_path: Path, knowledge_root: Path, key_source: Any, **kw: Any
) -> str:
    """Run *generator* over a store opened at *knowledge_root* (the generators take a store)."""
    with _store_over(knowledge_root) as store:
        return generator(bin_path, store, key_source, **kw)


@pytest.fixture
def knowledge_root(tmp_path: Path) -> Path:
    d = tmp_path / "knowledge"
    d.mkdir()
    return d


@pytest.fixture
def knowledge_store(knowledge_root: Path) -> Iterator[Any]:
    """A store over :func:`knowledge_root` (athenaeum#3919: ``install`` takes a store)."""
    with _store_over(knowledge_root) as facade:
        yield facade


@pytest.fixture
def api_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")


class TestInstallLaunchd:
    def test_install_writes_plist_and_loads(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader()
        result = schedule.install(
            knowledge_store, home=home, loader=loader, platform_override="launchd"
        )
        plist_path = home / "Library" / "LaunchAgents" / f"{schedule.LAUNCHD_LABEL}.plist"
        assert result.platform == "launchd"
        assert result.paths == (plist_path,)
        assert plist_path.is_file()
        assert "ANTHROPIC_API_KEY" in plist_path.read_text(encoding="utf-8")
        assert loader.calls == [(["launchctl", "load", "-w", str(plist_path)], None)]
        assert result.loader_returncode == 0

    def test_the_plist_that_embeds_the_key_is_owner_only(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        schedule.install(
            knowledge_store, home=home, loader=FakeLoader(), platform_override="launchd"
        )
        plist_path = home / "Library" / "LaunchAgents" / f"{schedule.LAUNCHD_LABEL}.plist"
        assert plist_path.stat().st_mode & 0o777 == 0o600

    def test_remove_unloads_and_deletes(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader()
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="launchd")
        plist_path = home / "Library" / "LaunchAgents" / f"{schedule.LAUNCHD_LABEL}.plist"
        assert plist_path.is_file()

        remove_result = schedule.remove(home=home, loader=loader, platform_override="launchd")
        assert remove_result.had_schedule is True
        assert remove_result.removed_paths == (plist_path,)
        assert not plist_path.exists()
        assert loader.calls[-1] == (["launchctl", "unload", str(plist_path)], None)

    def test_remove_with_nothing_installed_is_a_noop(self, home: Path) -> None:
        loader = FakeLoader()
        result = schedule.remove(home=home, loader=loader, platform_override="launchd")
        assert result.had_schedule is False
        assert result.removed_paths == ()
        assert loader.calls == []

    def test_status_reflects_install_and_remove(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader()
        assert schedule.status(home=home, platform_override="launchd").scheduled is False
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="launchd")
        assert schedule.status(home=home, platform_override="launchd").scheduled is True
        schedule.remove(home=home, loader=loader, platform_override="launchd")
        assert schedule.status(home=home, platform_override="launchd").scheduled is False


class TestInstallSystemd:
    def test_the_service_that_embeds_the_key_is_owner_only_and_a_looser_timer_keeps_its_mode(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        service_path, timer_path = _systemd_paths(home)
        timer_path.parent.mkdir(parents=True)
        timer_path.write_text("old", encoding="utf-8")
        timer_path.chmod(0o640)
        schedule.install(
            knowledge_store, home=home, loader=FakeLoader(), platform_override="systemd"
        )
        assert service_path.stat().st_mode & 0o777 == 0o600
        assert timer_path.stat().st_mode & 0o777 == 0o640

    def test_install_writes_units_and_enables(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader()
        result = schedule.install(
            knowledge_store, home=home, loader=loader, platform_override="systemd"
        )
        service_path, timer_path = _systemd_paths(home)
        assert result.paths == (service_path, timer_path)
        assert service_path.is_file() and timer_path.is_file()
        assert "ANTHROPIC_API_KEY=sk-test-not-real" in service_path.read_text(encoding="utf-8")
        timer_name = f"{schedule.SYSTEMD_UNIT_NAME}.timer"
        assert loader.calls == [
            (["systemctl", "--user", "daemon-reload"], None),
            (["systemctl", "--user", "enable", "--now", timer_name], None),
        ]

    def test_remove_disables_and_deletes_both_units(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader()
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        service_path, timer_path = _systemd_paths(home)

        result = schedule.remove(home=home, loader=loader, platform_override="systemd")
        assert result.had_schedule is True
        assert set(result.removed_paths) == {service_path, timer_path}
        assert not service_path.exists()
        assert not timer_path.exists()
        assert (
            ["systemctl", "--user", "disable", "--now", f"{schedule.SYSTEMD_UNIT_NAME}.timer"],
            None,
        ) in loader.calls

    def test_status_reflects_install_and_remove(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader()
        assert schedule.status(home=home, platform_override="systemd").scheduled is False
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        assert schedule.status(home=home, platform_override="systemd").scheduled is True
        schedule.remove(home=home, loader=loader, platform_override="systemd")
        assert schedule.status(home=home, platform_override="systemd").scheduled is False


def _stamp_path(data_home: Path) -> Path:
    return data_home / "systemd" / "timers" / f"stamp-{schedule.SYSTEMD_UNIT_NAME}.timer"


def _write_stamp(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")


class _CleanLoader(FakeLoader):
    """FakeLoader whose ``systemctl --user clean`` returns *clean_rc*, and on
    success deletes *stamp* the way the real systemd user manager does."""

    def __init__(self, clean_rc: int, stamp: Path | None = None) -> None:
        super().__init__()
        self.clean_rc = clean_rc
        self.stamp = stamp

    def __call__(self, argv: list[str], input_text: str | None = None) -> schedule.LoaderResult:
        if argv[:3] == ["systemctl", "--user", "clean"]:
            self.calls.append((argv, input_text))
            if self.clean_rc == 0 and self.stamp is not None and self.stamp.exists():
                self.stamp.unlink()
            err = "clean failed\n" if self.clean_rc else ""
            return schedule.LoaderResult(self.clean_rc, "", err)
        return super().__call__(argv, input_text)


class TestSystemdTimerStamp:
    """athenaeum#2707: ``remove`` must not leave the ``Persistent=true``
    timer's stamp file behind, even when ``systemctl clean`` is unavailable."""

    TIMER = f"{schedule.SYSTEMD_UNIT_NAME}.timer"

    def test_clean_runs_after_disable_and_before_daemon_reload(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader()
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        loader.calls.clear()
        schedule.remove(home=home, loader=loader, platform_override="systemd")
        assert [argv for argv, _ in loader.calls] == [
            ["systemctl", "--user", "disable", "--now", self.TIMER],
            ["systemctl", "--user", "clean", "--what=state", self.TIMER],
            ["systemctl", "--user", "daemon-reload"],
        ]

    def test_successful_clean_leaves_no_stamp(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        stamp = _stamp_path(home / ".local" / "share")
        loader = _CleanLoader(0, stamp)
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        _write_stamp(stamp)  # one timer tick
        result = schedule.remove(home=home, loader=loader, platform_override="systemd")
        assert not stamp.exists()
        assert result.loader_returncode == 0

    @pytest.mark.parametrize("clean_rc", [1, 127])
    def test_failed_or_missing_clean_falls_back_to_unlink(
        self, home: Path, knowledge_store: Any, api_key_env: None, clean_rc: int
    ) -> None:
        stamp = _stamp_path(home / ".local" / "share")
        loader = _CleanLoader(clean_rc)
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        _write_stamp(stamp)
        service_path, timer_path = _systemd_paths(home)

        result = schedule.remove(home=home, loader=loader, platform_override="systemd")

        assert not stamp.exists()
        assert set(result.removed_paths) == {service_path, timer_path, stamp}
        assert not service_path.exists() and not timer_path.exists()
        # A failed/absent `clean` does not fail `remove`.
        assert result.loader_returncode == 0
        assert result.had_schedule is True

    def test_no_stamp_is_fine(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = _CleanLoader(1)
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        result = schedule.remove(home=home, loader=loader, platform_override="systemd")
        assert set(result.removed_paths) == set(_systemd_paths(home))
        assert result.loader_returncode == 0

    def test_xdg_data_home_is_honoured_for_the_default_home(
        self,
        tmp_path: Path,
        home: Path,
        knowledge_store: Any,
        api_key_env: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        xdg = tmp_path / "xdg-data"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
        stamp = _stamp_path(xdg)
        default_stamp = _stamp_path(home / ".local" / "share")
        loader = _CleanLoader(1)
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        _write_stamp(stamp)
        _write_stamp(default_stamp)

        schedule.remove(loader=loader, platform_override="systemd")

        assert not stamp.exists()
        # Only the location systemd actually uses is touched.
        assert default_stamp.exists()

    def test_explicit_home_ignores_xdg_data_home(
        self,
        tmp_path: Path,
        home: Path,
        knowledge_store: Any,
        api_key_env: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        xdg = tmp_path / "invoking-user-data"
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
        outside = _stamp_path(xdg)
        inside = _stamp_path(home / ".local" / "share")
        loader = _CleanLoader(1)
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        _write_stamp(outside)
        _write_stamp(inside)

        schedule.remove(home=home, loader=loader, platform_override="systemd")

        assert not inside.exists()
        assert outside.exists()


class TestInstallClearsOrphanedSystemdStamp:
    """athenaeum#2721: a schedule removed by 0.25.0 or earlier left the
    ``Persistent=true`` timer stamp behind with no unit files. A fresh
    ``install`` must clear it before enabling the timer, so the new schedule
    does not fire a stale "missed" run at once."""

    TIMER = f"{schedule.SYSTEMD_UNIT_NAME}.timer"

    def test_orphaned_stamp_is_deleted_before_the_timer_is_enabled(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        stamp = _stamp_path(home / ".local" / "share")
        _write_stamp(stamp)  # what a pre-0.26.0 `remove` left behind
        service_path, timer_path = _systemd_paths(home)
        assert not service_path.exists() and not timer_path.exists()

        seen_at_enable: list[bool] = []

        class _Recorder(FakeLoader):
            def __call__(
                self, argv: list[str], input_text: str | None = None
            ) -> schedule.LoaderResult:
                if argv[:3] == ["systemctl", "--user", "enable"]:
                    seen_at_enable.append(stamp.exists())
                return super().__call__(argv, input_text)

        result = schedule.install(
            knowledge_store, home=home, loader=_Recorder(), platform_override="systemd"
        )

        assert not stamp.exists()
        assert seen_at_enable == [False]
        assert result.cleared_stamp == stamp
        assert result.loader_returncode == 0

    def test_no_stamp_reports_nothing_cleared(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        result = schedule.install(
            knowledge_store, home=home, loader=FakeLoader(), platform_override="systemd"
        )
        assert result.cleared_stamp is None

    def test_reinstall_over_a_live_schedule_keeps_its_stamp(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        stamp = _stamp_path(home / ".local" / "share")
        loader = FakeLoader()
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        _write_stamp(stamp)  # the live timer's own last-trigger state

        result = schedule.install(
            knowledge_store, home=home, loader=loader, platform_override="systemd"
        )

        assert stamp.exists()
        assert result.cleared_stamp is None

    def test_xdg_data_home_is_honoured_for_the_default_home(
        self,
        tmp_path: Path,
        home: Path,
        knowledge_store: Any,
        api_key_env: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        xdg = tmp_path / "xdg-data"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
        stamp = _stamp_path(xdg)
        default_stamp = _stamp_path(home / ".local" / "share")
        _write_stamp(stamp)
        _write_stamp(default_stamp)

        result = schedule.install(
            knowledge_store, loader=FakeLoader(), platform_override="systemd"
        )

        assert not stamp.exists()
        assert result.cleared_stamp == stamp
        # Only the location systemd actually uses is touched.
        assert default_stamp.exists()

    def test_explicit_home_ignores_xdg_data_home(
        self,
        tmp_path: Path,
        home: Path,
        knowledge_store: Any,
        api_key_env: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        xdg = tmp_path / "invoking-user-data"
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
        outside = _stamp_path(xdg)
        inside = _stamp_path(home / ".local" / "share")
        _write_stamp(outside)
        _write_stamp(inside)

        schedule.install(
            knowledge_store, home=home, loader=FakeLoader(), platform_override="systemd"
        )

        assert not inside.exists()
        assert outside.exists()

    @pytest.mark.parametrize("backend", ["launchd", "cron"])
    def test_other_backends_never_touch_the_stamp(
        self, home: Path, knowledge_store: Any, api_key_env: None, backend: str
    ) -> None:
        stamp = _stamp_path(home / ".local" / "share")
        _write_stamp(stamp)
        result = schedule.install(
            knowledge_store, home=home, loader=FakeLoader(), platform_override=backend
        )
        assert stamp.exists()
        assert result.cleared_stamp is None

    def test_cli_reports_the_cleared_stamp(
        self,
        home: Path,
        knowledge_root: Path,
        api_key_env: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        stamp = _stamp_path(home / ".local" / "share")
        _write_stamp(stamp)
        monkeypatch.setattr(schedule, "_default_loader", FakeLoader())

        rc, out, _err = _run_cli(
            [
                "schedule",
                "install",
                "--path",
                str(knowledge_root),
                "--home",
                str(home),
                "--backend",
                "systemd",
            ]
        )

        assert rc == 0, out
        assert f"cleared orphaned timer stamp: {stamp}" in out
        assert not stamp.exists()


class TestInstallCron:
    def test_install_embeds_the_resolved_root_of_a_store_opened_over_a_symlink(
        self, home: Path, knowledge_root: Path, tmp_path: Path, api_key_env: None
    ) -> None:
        """The unit runs the store's real directory, not the symlink it was opened by.

        athenaeum#3919 wave 2: ``install`` takes only a store and resolves its directory
        itself; the generators take the store and embed its directory as given.
        """
        link = tmp_path / "knowledge-link"
        link.symlink_to(knowledge_root, target_is_directory=True)
        loader = FakeLoader(crontab_body="")
        with _store_over(link) as store:
            schedule.install(store, home=home, loader=loader, platform_override="cron")
            line = schedule.generate_cron_line(
                Path("/opt/bin/athenaeum"),
                store,
                schedule.KeySource(kind="api_key"),
                hour=3,
                minute=0,
                log_path=home / "run.log",
            )
        assert f"--path {knowledge_root.resolve()} " in loader.crontab_body
        assert f"--path {store.directory()} " in line

    def test_install_writes_crontab_line(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body="0 1 * * * /some/other/job\n")
        result = schedule.install(
            knowledge_store, home=home, loader=loader, platform_override="cron"
        )
        assert result.platform == "cron"
        assert result.paths == ()
        # The pre-existing, unrelated line survives untouched; our tagged
        # line is appended.
        assert "/some/other/job" in loader.crontab_body
        assert schedule.CRON_TAG in loader.crontab_body
        assert "ANTHROPIC_API_KEY=sk-test-not-real" in loader.crontab_body

    def test_install_is_idempotent_on_the_cron_line(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body="")
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="cron")
        first_body = loader.crontab_body
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="cron")
        # Re-running install must not duplicate the tagged line.
        assert first_body.count(schedule.CRON_TAG) == 1
        assert loader.crontab_body.count(schedule.CRON_TAG) == 1

    def test_remove_deletes_only_the_tagged_line(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body="0 1 * * * /some/other/job\n")
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="cron")
        assert schedule.CRON_TAG in loader.crontab_body

        result = schedule.remove(home=home, loader=loader, platform_override="cron")
        assert result.had_schedule is True
        assert schedule.CRON_TAG not in loader.crontab_body
        assert "/some/other/job" in loader.crontab_body

    def test_remove_with_no_crontab_at_all_is_a_noop(self, home: Path) -> None:
        loader = FakeLoader(crontab_body=None)
        result = schedule.remove(home=home, loader=loader, platform_override="cron")
        assert result.had_schedule is False

    def test_status_reflects_install_and_remove(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body="")

        def _scheduled() -> bool:
            return schedule.status(home=home, loader=loader, platform_override="cron").scheduled

        assert _scheduled() is False
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="cron")
        assert _scheduled() is True
        schedule.remove(home=home, loader=loader, platform_override="cron")
        assert _scheduled() is False


class TestLogDirectoryLifecycle:
    """Review-response regression tests (Finding athenaeum#2408 review,
    HIGH): neither systemd's `StandardOutput=append:` nor cron's shell
    `>>` redirect creates a missing directory -- without `install` itself
    creating `_state_log_path(home).parent`, the generated schedule fails
    every single run on a fresh host (the exact AC3 outcome by a different
    route). `remove` deliberately leaves the directory and any log file in
    it alone (see `remove`'s own docstring)."""

    def test_systemd_install_creates_the_log_directory(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader()
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        assert (home / ".local" / "state" / "athenaeum").is_dir()

    def test_cron_install_creates_the_log_directory(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body="")
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="cron")
        assert (home / ".local" / "state" / "athenaeum").is_dir()

    def test_remove_deletes_the_cron_log_and_its_empty_directory(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body="0 1 * * * /some/other/job\n")
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="cron")
        log_dir = home / ".local" / "state" / "athenaeum"
        log_file = log_dir / "schedule-run.log"
        log_file.write_text("a previous run's output\n", encoding="utf-8")

        result = schedule.remove(home=home, loader=loader, platform_override="cron")

        assert result.had_schedule is True
        assert schedule.CRON_TAG not in loader.crontab_body
        assert not log_file.exists()
        assert not log_dir.exists()
        assert (home / ".local" / "state").is_dir()
        assert log_file in result.removed_logs

    def test_remove_keeps_files_it_did_not_create(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body="")
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="systemd")
        log_dir = home / ".local" / "state" / "athenaeum"
        (log_dir / "schedule-run.log").write_text("x\n", encoding="utf-8")
        other = log_dir / "notes.txt"
        other.write_text("mine\n", encoding="utf-8")

        schedule.remove(home=home, loader=loader, platform_override="systemd")

        assert not (log_dir / "schedule-run.log").exists()
        assert other.read_text(encoding="utf-8") == "mine\n"
        assert log_dir.is_dir()

    def test_remove_keep_logs_leaves_log_and_directory(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body=None)
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="cron")
        log_dir = home / ".local" / "state" / "athenaeum"
        log_file = log_dir / "schedule-run.log"
        log_file.write_text("keep me\n", encoding="utf-8")

        result = schedule.remove(
            home=home, loader=loader, platform_override="cron", keep_logs=True
        )

        assert log_file.read_text(encoding="utf-8") == "keep me\n"
        assert result.removed_logs == ()
        assert not (log_dir / "schedule-no-prior-crontab").exists()

    def test_launchd_remove_deletes_the_run_log_only(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader()
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="launchd")
        logs_dir = home / "Library" / "Logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_file = logs_dir / "athenaeum-run.log"
        log_file.write_text("out\n", encoding="utf-8")
        sibling = logs_dir / "other-app.log"
        sibling.write_text("not ours\n", encoding="utf-8")

        schedule.remove(home=home, loader=loader, platform_override="launchd")

        assert not log_file.exists()
        assert sibling.is_file()

    def test_launchd_remove_keep_logs(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader()
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="launchd")
        log_file = home / "Library" / "Logs" / "athenaeum-run.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("out\n", encoding="utf-8")
        schedule.remove(
            home=home, loader=loader, platform_override="launchd", keep_logs=True
        )
        assert log_file.is_file()


class TestCrontabDeletion:
    def test_empty_crontab_athenaeum_created_is_deleted(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body=None)
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="cron")
        assert loader.crontab_body is not None

        result = schedule.remove(home=home, loader=loader, platform_override="cron")

        assert loader.crontab_body is None
        assert result.crontab_deleted is True
        assert ["crontab", "-r"] in [c[0] for c in loader.calls]

    def test_reinstall_keeps_the_no_prior_crontab_record(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body=None)
        for _ in range(2):
            schedule.install(
                knowledge_store, home=home, loader=loader, platform_override="cron"
            )
        schedule.remove(home=home, loader=loader, platform_override="cron")
        assert loader.crontab_body is None

    def test_preexisting_empty_crontab_is_left_empty(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body="")
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="cron")
        result = schedule.remove(home=home, loader=loader, platform_override="cron")
        assert loader.crontab_body == ""
        assert result.crontab_deleted is False

    def test_install_without_record_leaves_empty_crontab(
        self, home: Path, api_key_env: None
    ) -> None:
        # An install made before the record existed: only the tagged line.
        loader = FakeLoader(crontab_body=f"0 3 * * * /x # {schedule.CRON_TAG}\n")
        result = schedule.remove(home=home, loader=loader, platform_override="cron")
        assert loader.crontab_body == ""
        assert result.crontab_deleted is False

    def test_other_entries_are_preserved_exactly(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        loader = FakeLoader(crontab_body=None)
        schedule.install(knowledge_store, home=home, loader=loader, platform_override="cron")
        # The user adds entries after install.
        loader.crontab_body = "0 1 * * * /a\n" + loader.crontab_body + "5 2 * * * /b\n"
        schedule.remove(home=home, loader=loader, platform_override="cron")
        assert loader.crontab_body == "0 1 * * * /a\n5 2 * * * /b\n"


class TestInstallRefusesWithoutKeySource:
    """AC3 counter-example, exercised through `install()` for every
    platform: no key source -> refuse, writing NOTHING."""

    @pytest.mark.parametrize("plat", ["launchd", "systemd", "cron"])
    def test_install_refuses_and_writes_nothing(
        self, home: Path, knowledge_store: Any, plat: str
    ) -> None:
        loader = FakeLoader(crontab_body="")
        with pytest.raises(schedule.NoKeySourceError):
            schedule.install(knowledge_store, home=home, loader=loader, platform_override=plat)
        # Nothing was written anywhere under `home`, and the loader was
        # never invoked -- the refusal happens before any I/O.
        assert not any(home.rglob("*"))
        assert loader.calls == []


# ---------------------------------------------------------------------------
# CLI integration (install + remove), loader mocked at the module seam.
# ---------------------------------------------------------------------------


class TestCLI:
    def test_cli_install_then_remove(
        self, home: Path, knowledge_root: Path, api_key_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loader = FakeLoader()
        monkeypatch.setattr(schedule, "_default_loader", loader)

        rc, out, _err = _run_cli(
            [
                "schedule",
                "install",
                "--path",
                str(knowledge_root),
                "--home",
                str(home),
                "--backend",
                "cron",
            ]
        )
        assert rc == 0, out
        assert "schedule installed" in out
        assert schedule.status(home=home, loader=loader, platform_override="cron").scheduled

        rc, out, _err = _run_cli(
            ["schedule", "remove", "--home", str(home), "--backend", "cron"]
        )
        assert rc == 0, out
        assert "schedule removed" in out
        assert not schedule.status(home=home, loader=loader, platform_override="cron").scheduled

    def test_cli_remove_keep_logs(
        self, home: Path, knowledge_root: Path, api_key_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loader = FakeLoader(crontab_body=None)
        monkeypatch.setattr(schedule, "_default_loader", loader)
        common = ["--home", str(home), "--backend", "cron"]
        rc, _out, _err = _run_cli(["schedule", "install", "--path", str(knowledge_root), *common])
        assert rc == 0
        log_file = home / ".local" / "state" / "athenaeum" / "schedule-run.log"
        log_file.write_text("keep\n", encoding="utf-8")

        rc, _out, _err = _run_cli(["schedule", "remove", "--keep-logs", *common])
        assert rc == 0
        assert log_file.is_file()

        rc, _out, _err = _run_cli(["schedule", "install", "--path", str(knowledge_root), *common])
        rc, out, _err = _run_cli(["schedule", "remove", *common])
        assert rc == 0
        assert not log_file.exists()
        assert "deleted" in out

    def test_cli_install_refuses_without_key_source(
        self, home: Path, knowledge_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loader = FakeLoader(crontab_body="")
        monkeypatch.setattr(schedule, "_default_loader", loader)

        rc, _out, err = _run_cli(
            [
                "schedule",
                "install",
                "--path",
                str(knowledge_root),
                "--home",
                str(home),
                "--backend",
                "cron",
            ]
        )
        assert rc == 1
        assert "no key source" in err
        assert not any(home.rglob("*"))

    def test_cli_remove_with_nothing_installed_exits_zero(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loader = FakeLoader(crontab_body="")
        monkeypatch.setattr(schedule, "_default_loader", loader)
        rc, out, _err = _run_cli(["schedule", "remove", "--home", str(home), "--backend", "cron"])
        assert rc == 0
        assert "no cron schedule was installed" in out


# ---------------------------------------------------------------------------
# resolve_athenaeum_binary: running environment beats PATH (athenaeum#2583).
# ---------------------------------------------------------------------------


def _fake_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class TestResolveAthenaeumBinary:
    def test_console_script_beside_interpreter_beats_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        venv_bin = tmp_path / "venv" / "bin"
        mine = _fake_exe(venv_bin / "athenaeum")
        (venv_bin / "python").write_text("", encoding="utf-8")
        other = _fake_exe(tmp_path / "other" / "athenaeum")
        monkeypatch.setenv("PATH", str(other.parent))
        monkeypatch.setattr(schedule.sys, "executable", str(venv_bin / "python"))
        monkeypatch.setattr(schedule.sys, "argv", ["python"])
        assert schedule.resolve_athenaeum_binary() == mine.resolve()

    def test_argv0_entry_point_beats_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mine = _fake_exe(tmp_path / "pinned" / "athenaeum")
        other = _fake_exe(tmp_path / "other" / "athenaeum")
        monkeypatch.setenv("PATH", str(other.parent))
        monkeypatch.setattr(schedule.sys, "executable", str(tmp_path / "nowhere" / "python"))
        monkeypatch.setattr(schedule.sys, "argv", [str(mine), "schedule", "install"])
        assert schedule.resolve_athenaeum_binary() == mine.resolve()

    def test_falls_back_to_path_when_environment_has_no_script(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        other = _fake_exe(tmp_path / "other" / "athenaeum")
        monkeypatch.setenv("PATH", str(other.parent))
        monkeypatch.setattr(schedule.sys, "executable", str(tmp_path / "empty" / "python"))
        monkeypatch.setattr(schedule.sys, "argv", ["-m"])
        assert schedule.resolve_athenaeum_binary() == other.resolve()

    def test_install_reports_and_embeds_the_running_environments_binary(
        self,
        tmp_path: Path,
        home: Path,
        knowledge_root: Path,
        api_key_env: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        venv_bin = tmp_path / "venv" / "bin"
        mine = _fake_exe(venv_bin / "athenaeum")
        other = _fake_exe(tmp_path / "other" / "athenaeum")
        monkeypatch.setenv("PATH", str(other.parent))
        monkeypatch.setattr(schedule.sys, "executable", str(venv_bin / "python"))
        monkeypatch.setattr(schedule.sys, "argv", ["python"])
        monkeypatch.setattr(schedule, "_default_loader", FakeLoader())

        rc, out, _err = _run_cli(
            [
                "schedule",
                "install",
                "--path",
                str(knowledge_root),
                "--home",
                str(home),
                "--backend",
                "launchd",
            ]
        )
        assert rc == 0, out
        assert f"athenaeum binary: {mine.resolve()}" in out
        plist = home / "Library" / "LaunchAgents" / f"{schedule.LAUNCHD_LABEL}.plist"
        assert f"<string>{mine.resolve()}</string>" in plist.read_text(encoding="utf-8")
        assert str(other.resolve()) not in plist.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# The unit carries a non-default cache directory (athenaeum#2584).
# ---------------------------------------------------------------------------


class TestCacheDirCarriedIntoUnit:
    @pytest.fixture(autouse=True)
    def _isolate_cache_env(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("ATHENAEUM_CACHE_DIR", raising=False)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")

    def _unit_text(self, backend: str, home: Path, loader: FakeLoader) -> str:
        if backend == "launchd":
            path = home / "Library" / "LaunchAgents" / f"{schedule.LAUNCHD_LABEL}.plist"
            return path.read_text(encoding="utf-8")
        if backend == "systemd":
            return _systemd_paths(home)[0].read_text(encoding="utf-8")
        return loader.calls[-1][1] or ""

    @pytest.mark.parametrize("backend", ["launchd", "systemd", "cron"])
    def test_flag_sets_cache_dir_in_every_backend(
        self, backend: str, tmp_path: Path, home: Path, knowledge_store: Any
    ) -> None:
        cache = tmp_path / "other cache"
        loader = FakeLoader()
        schedule.install(
            knowledge_store,
            cache_dir=cache,
            home=home,
            loader=loader,
            platform_override=backend,  # type: ignore[arg-type]
        )
        text = self._unit_text(backend, home, loader)
        value = str(cache.resolve())
        if backend == "launchd":
            assert "<key>ATHENAEUM_CACHE_DIR</key>" in text
            assert f"<string>{value}</string>" in text
            plistlib.loads(text.encode("utf-8"))
        elif backend == "systemd":
            assert f'Environment="ATHENAEUM_CACHE_DIR={value}"' in text
        else:
            assert f"ATHENAEUM_CACHE_DIR={shlex.quote(value)} " in text

    @pytest.mark.parametrize("backend", ["launchd", "systemd", "cron"])
    def test_env_var_sets_cache_dir_in_every_backend(
        self,
        backend: str,
        tmp_path: Path,
        home: Path,
        knowledge_store: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cache = tmp_path / "envcache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
        loader = FakeLoader()
        schedule.install(
            knowledge_store,
            home=home,
            loader=loader,
            platform_override=backend,  # type: ignore[arg-type]
        )
        assert "ATHENAEUM_CACHE_DIR" in self._unit_text(backend, home, loader)
        assert str(cache.resolve()) in self._unit_text(backend, home, loader)

    @pytest.mark.parametrize("backend", ["launchd", "systemd", "cron"])
    def test_default_cache_dir_adds_nothing(
        self,
        backend: str,
        home: Path,
        knowledge_store: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from athenaeum.config_core import DEFAULT_CACHE_DIR

        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(DEFAULT_CACHE_DIR.expanduser()))
        loader = FakeLoader()
        schedule.install(
            knowledge_store,
            home=home,
            loader=loader,
            platform_override=backend,  # type: ignore[arg-type]
        )
        assert "ATHENAEUM_CACHE_DIR" not in self._unit_text(backend, home, loader)


# athenaeum#4200: an unreadable crontab is an unknown state, not an absent schedule.


def _unreadable_crontab(calls: list[list[str]]) -> Any:
    def _load(argv: list[str], input_text: str | None = None) -> schedule.LoaderResult:
        calls.append(argv)
        return schedule.LoaderResult(1, "", "crontab: tabs/me: Permission denied\n")

    return _load


class TestUnreadableCrontab:
    @staticmethod
    def _remove_cli(home: Path, *extra: str) -> int:
        from athenaeum import cli

        return cli.main(
            ["schedule", "remove", "--home", str(home), "--backend", "cron", *extra]
        )

    def test_remove_exits_nonzero_and_writes_nothing(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        calls: list[list[str]] = []
        monkeypatch.setattr(schedule, "_default_loader", _unreadable_crontab(calls))

        assert self._remove_cli(home) == 1

        captured = capsys.readouterr()
        assert "Permission denied" in captured.err
        assert "was installed" not in captured.out
        assert calls == [["crontab", "-l"]]

    def test_remove_with_no_crontab_still_exits_zero(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(schedule, "_default_loader", FakeLoader(crontab_body=None))

        assert self._remove_cli(home) == 0
        assert "no cron schedule was installed" in capsys.readouterr().out

    def test_status_is_unknown(self, home: Path) -> None:
        result = schedule.status(
            home=home, loader=_unreadable_crontab([]), platform_override="cron"
        )

        assert result.scheduled is None
        assert "unknown" in result.detail
        assert "Permission denied" in result.detail

    def test_doctor_says_unknown(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import doctor

        monkeypatch.setattr(schedule, "_default_loader", _unreadable_crontab([]))

        result = doctor.check_schedule_state(home=home, platform_override="cron")

        assert result.status == "warn"
        assert "unknown" in result.detail
        assert "not scheduled" not in result.detail

    def test_interval_status_is_unknown(
        self, home: Path, knowledge_store: Any, api_key_env: None
    ) -> None:
        from athenaeum import schedule_interval

        schedule_interval.install(
            knowledge_store,
            home=home,
            loader=FakeLoader(crontab_body=""),
            platform_override="cron",
        )

        result = schedule_interval.status(home=home, loader=_unreadable_crontab([]))

        assert result.installed is None
        assert "unknown" in result.detail
        assert "missing" not in result.detail


class TestCrontabAnswers:
    @staticmethod
    def _loader(result: schedule.LoaderResult, calls: list[list[str]]) -> Any:
        def _load(argv: list[str], input_text: str | None = None) -> schedule.LoaderResult:
            calls.append(argv)
            return result

        return _load

    @pytest.mark.parametrize(
        "result",
        [
            schedule.LoaderResult(127, "", "crontab: [Errno 2] No such file or directory"),
            schedule.LoaderResult(1, "", "crontab: no crontab directory: Permission denied"),
        ],
        ids=["exit-127", "other-no-crontab-text"],
    )
    def test_is_unknown(self, home: Path, result: schedule.LoaderResult) -> None:
        calls: list[list[str]] = []
        loader = self._loader(result, calls)

        with pytest.raises(schedule.CrontabReadError):
            schedule.remove(home=home, loader=loader, platform_override="cron")

        assert calls == [["crontab", "-l"]]
        status = schedule.status(home=home, loader=loader, platform_override="cron")
        assert status.scheduled is None

    @pytest.mark.parametrize("interval", [False, True], ids=["nightly", "interval"])
    def test_a_failed_write_is_not_reported_as_removed(
        self,
        home: Path,
        knowledge_store: Any,
        api_key_env: None,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        interval: bool,
    ) -> None:
        from athenaeum import cli, schedule_interval

        loader = FakeLoader(crontab_body="")
        install = schedule_interval.install if interval else schedule.install
        install(knowledge_store, home=home, loader=loader, platform_override="cron")
        loader.returncode, loader.stderr = 1, "write refused"
        monkeypatch.setattr(schedule, "_default_loader", loader)
        argv = ["schedule", "remove", "--home", str(home), "--backend", "cron"]

        assert cli.main(argv + (["--interval"] if interval else [])) == 1

        captured = capsys.readouterr()
        assert "removed" not in captured.out
        assert "write refused" in captured.err
        if interval:
            assert schedule_interval.read_record(home) is not None


def test_launchd_plist_escapes_xml_characters(tmp_path: Path) -> None:
    """athenaeum#4045: ``&``, ``<`` or ``>`` in a path or value broke the plist."""
    import plistlib

    bin_path = tmp_path / "R&D <x>" / "athenaeum"
    knowledge_root = tmp_path / "R&D <knowledge>"
    log_path = tmp_path / "a>b&c" / "log"
    value = "sk-<a&b>"
    content = _generate(
        schedule.generate_launchd_plist,
        bin_path,
        knowledge_root,
        schedule.KeySource(kind="api_key", env={"ANTHROPIC_API_KEY": value}),
        hour=3,
        minute=0,
        log_path=log_path,
    )
    parsed = plistlib.loads(content.encode("utf-8"))
    assert parsed["ProgramArguments"][0] == str(bin_path)
    assert parsed["ProgramArguments"][3] == str(knowledge_root)
    assert parsed["EnvironmentVariables"] == {"ANTHROPIC_API_KEY": value}
    assert parsed["StandardOutPath"] == str(log_path)
    assert parsed["StandardErrorPath"] == str(log_path)
