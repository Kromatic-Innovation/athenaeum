# SPDX-License-Identifier: Apache-2.0
"""``athenaeum schedule install`` / ``remove`` — a recurring `athenaeum run`
schedule (issue athenaeum#2304, split off the install epic athenaeum#2296).

**Motivation (see the issue body):** nothing schedules the nightly compile
for a Claude Code sidecar install (``docs/guides/sidecar.md``,
``docs/guides/claude-code.md``) — an operator is left to hand-write a cron
line or copy ``examples/claude-code/com.athenaeum.run.plist`` themselves, and
the single most common way to get that wrong is the exact failure named in
``docs/guides/troubleshooting.md``'s "Claude Code auth" table: the key that
satisfies the Claude Code hooks (via ``~/.cache/athenaeum/config.env``) is
NOT read by ``athenaeum run`` itself, so a hand-written schedule compiles
fine interactively and then fails every night under cron/launchd with
``ANTHROPIC_API_KEY not set``. This module exists to generate a unit that
gets the environment right the first time, and to refuse outright (AC3)
rather than install something that is guaranteed to fail every run.

**Scope split (operator ruling 2026-11-10):** this module only generates
units, writes them to disk, and invokes the platform loader — every loader
call is injectable (:data:`LoaderFn`) and every test exercises this module
against a TEMPORARY home directory with the loader mocked. Verifying a REAL
scheduled tick fires on a real macOS/Linux host, logged in or not, is
athenaeum#2366 and is explicitly out of scope here.

**Three platforms, three generators, one shared contract:**

- macOS -- a launchd ``LaunchAgent`` plist, generated from the same shape as
  the existing hand-written ``examples/claude-code/com.athenaeum.run.plist``
  (:func:`generate_launchd_plist`), loaded with ``launchctl load -w``.
- Linux with a systemd user session (``systemctl`` on ``PATH``) -- a
  ``systemd --user`` service + calendar timer pair
  (:func:`generate_systemd_service` / :func:`generate_systemd_timer`),
  enabled with ``systemctl --user enable --now``. Chosen over cron as the
  Linux default (a reversible default -- see :func:`detect_platform`)
  because a user timer survives independently of any particular shell and
  reports its own run history via ``journalctl``.
- Linux without a systemd user session -- a tagged crontab line
  (:func:`generate_cron_line`), installed via ``crontab -``.

**The key-source contract (AC2 + AC3).** :func:`resolve_key_source` resolves
the SAME global ``llm.provider`` chain :func:`athenaeum.provider.resolve_provider`
already defines (env > yaml > ``"api"`` default) -- not a second guess at
it -- and returns a small environment-variable map that the three
generators embed VERBATIM into the unit, so the schedule never depends on a
login shell to resolve it:

- ``api`` provider: ``ANTHROPIC_API_KEY``, read from the process env or the
  cached ``<cache_dir>/config.env`` (the same two seams
  :func:`athenaeum.doctor.check_key_mode` reads, intentionally duplicated
  here rather than imported -- that module's own docstring already
  documents this exact duplication convention for ``config.env`` readers,
  e.g. :func:`athenaeum.claude_code_adapter._load_config_env`).
- ``claude-cli`` provider: :func:`athenaeum.provider.preflight_provider`
  must find the ``claude`` binary; its RESOLVED ABSOLUTE PATH is embedded as
  ``ATHENAEUM_CLAUDE_CLI_BIN`` (a knob :mod:`athenaeum.provider` already
  reads) rather than relying on the scheduled job's restricted ``PATH`` to
  find a bare ``claude`` the way an interactive shell would.
- **Cache directory (athenaeum#2584):** when ``install``'s resolved cache
  directory (``--cache-dir`` > ``ATHENAEUM_CACHE_DIR`` > default) is not the
  default, the unit also embeds ``ATHENAEUM_CACHE_DIR`` so the scheduled
  ``athenaeum run`` reads and writes the same cache the key was read from.
- **Neither resolves (AC3 counter-example):** :func:`resolve_key_source`
  raises :class:`NoKeySourceError` and ``install`` refuses outright, naming
  the exact fix, instead of installing a schedule that fails every night.

**Single-flight protection is NOT reimplemented here (per the issue's own
Plan).** The generated unit's only job is to invoke ``athenaeum run``, which
already takes :class:`athenaeum.storage.runlock.RunLock` itself
(:func:`athenaeum._cmd_run.cmd_run`) -- so a scheduled tick overlapping a
manual run is already serialized by the lock `run` already holds. `install`/
`remove` themselves never touch the knowledge root's git state (they only
read/write the unit file(s) under ``home`` and shell out to the platform
loader), so neither takes the run lock itself and neither appears in
``docs/reference/exit-codes.md``'s ``EXIT_LOCK_HELD`` producer list.

**Scope limitation, stated plainly:** the embedded key source resolves the
GLOBAL ``llm.provider`` only (the same default every one of ``run``'s five
LLM knobs falls back to absent a ``llm.providers.<knob>`` override). An
operator who overrides an individual knob (``llm.providers.write``, etc.) to
a DIFFERENT provider than the global default is responsible for embedding
that knob's own key some other way -- this module does not attempt to
enumerate and resolve all five independently.

Layering: L4 domain/pipeline. Imports :mod:`athenaeum.config` (L2) and
:mod:`athenaeum.provider` (L3), both function-local, matching every other
best-effort/advisory reader's own discipline (see :mod:`athenaeum.doctor`'s
own docstring for the same note). Nothing above L4 imports this module.
"""

from __future__ import annotations

import os
import platform
import shlex
import string
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from xml.sax.saxutils import escape

from athenaeum.config import parse_config_env
from athenaeum.storage import local

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade


#: One loader subprocess call's outcome: (returncode, stdout, stderr).
#: Tests substitute :data:`LoaderFn` so no real ``launchctl``/``systemctl``/
#: ``crontab`` process is ever spawned (mirrors
#: :data:`athenaeum.doctor.FetchFn`'s same injection shape).
@dataclass(frozen=True)
class LoaderResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


#: ``(argv, stdin_text_or_None) -> LoaderResult``. ``stdin_text`` carries the
#: new crontab body for ``crontab -``; every other call passes ``None``.
LoaderFn = Callable[[list[str], "str | None"], LoaderResult]


def _default_loader(argv: list[str], input_text: str | None = None) -> LoaderResult:
    try:
        proc = local.run(argv, input=input_text, capture_output=True, text=True, check=False)
    except OSError as exc:
        # The platform's own loader binary is missing (e.g. a dev container
        # with no `crontab`) -- report it as a failed call rather than
        # crashing `install`/`remove` outright.
        return LoaderResult(127, "", f"{argv[0]}: {exc}")
    return LoaderResult(proc.returncode, proc.stdout, proc.stderr)


class NoKeySourceError(RuntimeError):
    """Raised by :func:`resolve_key_source` when no key source resolves
    (issue athenaeum#2304 AC3) -- the counter-example ``install`` must refuse
    for, rather than schedule a job that fails every night."""


class UnsupportedPlatformError(RuntimeError):
    """Raised by :func:`detect_platform` for a platform with no generator
    (Windows -- out of scope here, tracked by athenaeum#2203)."""


Platform = Literal["launchd", "systemd", "cron"]

#: Default schedule time (03:00 local), matching
#: ``examples/claude-code/com.athenaeum.run.plist``'s own
#: ``StartCalendarInterval`` and this directory's README "Option B" cron line.
DEFAULT_HOUR = 3
DEFAULT_MINUTE = 0

LAUNCHD_LABEL = "com.athenaeum.run"
SYSTEMD_UNIT_NAME = "athenaeum-run"
#: Trailing marker every generated crontab line carries, so install/remove/
#: status can find (and ONLY touch) the line this module itself wrote,
#: leaving every other crontab entry byte-for-byte untouched.
CRON_TAG = "athenaeum-schedule-managed"
#: The tag on the interval line (:mod:`athenaeum.schedule_interval`, athenaeum#4163).
#: Neither tag contains the other: each unit finds its own line by substring.
INTERVAL_CRON_TAG = "athenaeum-interval-managed"


@dataclass(frozen=True)
class KeySource:
    """Resolved environment to embed verbatim in the generated unit."""

    kind: Literal["api_key", "claude_cli"]
    env: dict[str, str] = field(default_factory=dict)


def _read_cached_config_env(cache_dir: Path) -> dict[str, str]:
    """Read-only ``KEY=VALUE`` parse of ``<cache_dir>/config.env``.

    A sibling of :func:`athenaeum.doctor._read_cached_config_env`: both parse
    through :func:`athenaeum.config.parse_config_env` and differ only in that
    this reader lets a :class:`athenaeum.storage.local.LocalRefusal` propagate.
    """
    try:
        raw = local.secret("config_env", cache_dir=cache_dir).read()
    except OSError:
        return {}
    if raw is None:
        return {}
    return parse_config_env(raw.decode("utf-8"))


def resolve_key_source(config: dict[str, Any] | None, cache_dir: Path) -> KeySource:
    """Resolve the environment a scheduled ``athenaeum run`` needs to find
    its key source WITHOUT a login shell (issue athenaeum#2304 AC2), or raise
    :class:`NoKeySourceError` naming exactly why none is available (AC3).
    """
    from athenaeum.provider import ProviderConfigError, preflight_provider, resolve_provider

    try:
        provider = resolve_provider(config)
    except ProviderConfigError as exc:
        raise NoKeySourceError(str(exc)) from exc

    if provider == "claude-cli":
        error = preflight_provider("claude-cli")
        if error is not None:
            raise NoKeySourceError(f"llm.provider is claude-cli but it cannot run: {error}")
        bin_name = os.environ.get("ATHENAEUM_CLAUDE_CLI_BIN") or "claude"
        resolved = local.which(bin_name, executable=True) or bin_name
        return KeySource(
            kind="claude_cli",
            env={"ATHENAEUM_CLAUDE_CLI_BIN": str(local.probe(resolved).resolved)},
        )

    # provider == "api"
    key = os.environ.get("ANTHROPIC_API_KEY") or _read_cached_config_env(cache_dir).get(
        "ANTHROPIC_API_KEY"
    )
    if not key:
        raise NoKeySourceError(
            "no key source available: no ANTHROPIC_API_KEY in the process "
            f"environment or cached {cache_dir / 'config.env'}, and "
            "llm.provider is not claude-cli. Refusing to install a schedule "
            "that would fail every night -- set ANTHROPIC_API_KEY, run a "
            "Claude Code session so the hooks cache one, or set "
            "llm.provider: claude-cli and log in with `claude`."
        )
    return KeySource(kind="api_key", env={"ANTHROPIC_API_KEY": key})


def detect_platform(
    *, system: str | None = None, systemctl_available: bool | None = None
) -> Platform:
    """Which generator applies here (issue athenaeum#2304 AC1).

    ``system``/``systemctl_available`` are injectable so tests exercise all
    three branches without needing the actual host they run on to match.
    **Reversible default:** Linux prefers a systemd user timer over cron
    whenever ``systemctl`` is on ``PATH`` -- a timer survives independently
    of any shell and is inspectable via ``journalctl``, whereas a crontab
    line is the right fallback for a minimal/non-systemd Linux box. Either
    is a valid reading of the issue's "a cron or systemd entry on Linux";
    ``--backend`` on the CLI overrides this detection either way.
    """
    sys_name = system if system is not None else platform.system()
    if sys_name == "Darwin":
        return "launchd"
    if sys_name == "Linux":
        available = (
            systemctl_available
            if systemctl_available is not None
            else local.which("systemctl", executable=True) is not None
        )
        return "systemd" if available else "cron"
    raise UnsupportedPlatformError(
        f"athenaeum schedule has no generator for platform {sys_name!r} "
        "(Windows is out of scope -- see athenaeum#2203)"
    )


def _is_runnable_file(path: Path) -> bool:
    return local.which(str(path), executable=True) is not None


def resolve_athenaeum_binary() -> Path:
    """Absolute path to the ``athenaeum`` console script (AC2's "absolute
    paths"), matching the hand-written example plist's own
    ``/REPLACE_ME/path/to/venv/bin/athenaeum`` -- resolved for real instead
    of left as a placeholder.

    The running environment wins over ``PATH`` (athenaeum#2583): an operator
    who runs ``install`` from a pinned venv expects that venv's engine to run
    at 03:00, even when a different ``athenaeum`` sits earlier on ``PATH``.
    Order: ``sys.argv[0]`` when it is an ``athenaeum`` entry point with an
    explicit directory, the console script beside ``sys.executable``, then
    ``shutil.which`` as the last resort (and, failing that, the sibling path
    of the interpreter so the unit at least names the expected location).
    """
    argv0 = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if (
        argv0 is not None
        and argv0.name == "athenaeum"
        and argv0.parent != Path(".")
        and _is_runnable_file(argv0)
    ):
        return local.probe(argv0).resolved
    beside = Path(sys.executable).parent / "athenaeum"
    if _is_runnable_file(beside):
        return local.probe(beside).resolved
    found = local.which("athenaeum", executable=True)
    if found:
        return local.probe(found).resolved
    return local.probe(beside).resolved


# ---------------------------------------------------------------------------
# Per-platform paths.
# ---------------------------------------------------------------------------


def _launchd_plist_path(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def _launchd_log_path(home: Path) -> Path:
    return home / "Library" / "Logs" / "athenaeum-run.log"


def _systemd_dir(home: Path) -> Path:
    return home / ".config" / "systemd" / "user"


def _systemd_service_path(home: Path) -> Path:
    return _systemd_dir(home) / f"{SYSTEMD_UNIT_NAME}.service"


def _systemd_timer_path(home: Path) -> Path:
    return _systemd_dir(home) / f"{SYSTEMD_UNIT_NAME}.timer"


def _systemd_timer_stamp_path(home: Path, *, honour_xdg: bool) -> Path:
    """Where the systemd user manager keeps the ``Persistent=true`` timer's
    last-trigger stamp (athenaeum#2707): ``$XDG_DATA_HOME/systemd/timers/
    stamp-<unit>.timer``, defaulting ``XDG_DATA_HOME`` to ``~/.local/share``.

    ``XDG_DATA_HOME`` is honoured only when *honour_xdg* -- i.e. when the
    caller did not pass an explicit ``home`` -- so a ``remove`` pointed at a
    temporary or alternate home never reaches into the invoking user's own
    data directory. An empty or relative value is ignored, as the XDG Base
    Directory spec requires.
    """
    data_home = home / ".local" / "share"
    if honour_xdg:
        xdg = os.environ.get("XDG_DATA_HOME", "")
        if xdg and Path(xdg).is_absolute():
            data_home = Path(xdg)
    return data_home / "systemd" / "timers" / f"stamp-{SYSTEMD_UNIT_NAME}.timer"


def _state_log_path(home: Path) -> Path:
    """Shared log destination for the Linux generators.

    ``install`` creates this path's PARENT directory (Finding athenaeum#2408
    review, HIGH) before writing the systemd unit / crontab line that
    reference it -- neither systemd's ``StandardOutput=append:`` nor cron's
    shell ``>>`` redirect creates a missing directory, so without that
    ``mkdir`` the schedule fails every run on a fresh host. ``remove``
    deletes this log and, if empty, the directory (athenaeum#2596) unless
    ``--keep-logs``.
    """
    return home / ".local" / "state" / "athenaeum" / "schedule-run.log"


#: Marker ``install`` writes beside the Linux run log when the cron backend
#: found NO crontab for the user (athenaeum#2596). ``remove`` consults it to
#: decide whether an emptied crontab was created by athenaeum (delete it) or
#: pre-existed (leave it). An install made before this marker existed has none,
#: and ``remove`` then leaves an empty crontab rather than delete one the user
#: might own.
_NO_PRIOR_CRONTAB_MARKER = "schedule-no-prior-crontab"


def _no_prior_crontab_marker_path(home: Path) -> Path:
    return _state_log_path(home).parent / _NO_PRIOR_CRONTAB_MARKER


# The paths above name where each file is (for the generated units and the results);
# every read, write and removal goes through the host kind of the same location.


def _host_file(kind: str, home: Path, *, honour_xdg: bool = False) -> local.HostFile:
    """The host file of *kind* under *home*; *honour_xdg* lets the XDG variables apply."""
    return local.host_file(kind, home=None if honour_xdg else home)


def _is_file(host_file: local.HostFile) -> bool:
    return host_file.probe().is_file


def _unlink_if_present(host_file: local.HostFile) -> bool:
    """Remove the file, or the link itself; ``False`` when nothing was there to remove.

    A directory at the name is left alone, as it always was.
    """
    found = host_file.probe()
    if found.is_file or found.is_symlink:
        host_file.remove()
        return True
    return False


#: Characters that render unquoted in a systemd unit's word-split settings
#: (``ExecStart=``, ``Environment=`` -- systemd.service(5) "Command Lines")
#: with no ambiguity. Deliberately excludes whitespace, quote/backslash
#: characters, and `%` (a specifier-expansion prefix in systemd unit files --
#: a literal `%` must be doubled, which only the quoted branch below does).
_SYSTEMD_UNQUOTED_SAFE = frozenset(string.ascii_letters + string.digits + "-_./:=@")


def _systemd_quote(value: str) -> str:
    """Quote *value* for embedding in a systemd unit's ``ExecStart=`` /
    ``Environment=`` lines.

    This is systemd's own "Command Lines" quoting (systemd.service(5)), NOT
    POSIX shell quoting -- systemd is not a shell (no globbing, no `$()`,
    different escape rules), so pasting :func:`shlex.quote` output into a
    unit file is itself a bug. Mirrors ``shlex.quote``'s "only quote when
    the bare token isn't already safe" behaviour so a plain path with no
    special characters renders unquoted, same as before this fix.
    """
    if value and all(ch in _SYSTEMD_UNQUOTED_SAFE for ch in value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


# ---------------------------------------------------------------------------
# Generators -- pure string-building, no I/O (issue athenaeum#2304 AC2: every
# assertion the tests make is on this returned text).
# ---------------------------------------------------------------------------


def generate_launchd_plist(
    athenaeum_bin: Path,
    store: StorageFacade,
    key_source: KeySource,
    *,
    hour: int,
    minute: int,
    log_path: Path,
) -> str:
    """Launchd plist, same shape as
    ``examples/claude-code/com.athenaeum.run.plist`` (this issue's own Plan
    names that file as the template).

    Unlike the systemd/cron generators below, no path-quoting is needed
    here: each ``ProgramArguments`` entry is its own XML ``<string>``
    element, so a space inside one is literal element text -- there is no
    line-oriented word-splitting for XML to misinterpret (confirmed per
    Finding athenaeum#2408 review, MEDIUM; see
    ``test_launchd_plist_survives_a_space_in_every_path``).
    """
    return _launchd_plist(
        athenaeum_bin, store.directory(), key_source, hour=hour, minute=minute, log_path=log_path
    )


def _launchd_plist(
    athenaeum_bin: Path,
    run_dir: Path,
    key_source: KeySource,
    *,
    hour: int,
    minute: int,
    log_path: Path,
) -> str:
    """The plist text, running ``athenaeum run --path <run_dir>``.

    Every interpolated path, name and value is XML-escaped: an ``&``, ``<`` or
    ``>`` in one made the whole file unloadable (athenaeum#4045).
    """
    env_entries = "".join(
        f"    <key>{escape(name)}</key>\n    <string>{escape(value)}</string>\n"
        for name, value in key_source.env.items()
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        # No `--` anywhere in the comment BODY: XML forbids it outside the
        # closing delimiter, and launchd's property-list parser (like
        # plistlib) rejects the whole file for it -- which would make every
        # generated macOS unit unloadable.
        "<!-- Generated by `athenaeum schedule install`; do not edit by "
        "hand. Re-run install to regenerate. -->\n"
        '<plist version="1.0">\n'
        "<dict>\n"
        "  <key>Label</key>\n"
        f"  <string>{LAUNCHD_LABEL}</string>\n"
        "  <key>ProgramArguments</key>\n"
        "  <array>\n"
        f"    <string>{escape(str(athenaeum_bin))}</string>\n"
        "    <string>run</string>\n"
        "    <string>--path</string>\n"
        f"    <string>{escape(str(run_dir))}</string>\n"
        "  </array>\n"
        "  <key>EnvironmentVariables</key>\n"
        "  <dict>\n"
        f"{env_entries}"
        "  </dict>\n"
        "  <key>StartCalendarInterval</key>\n"
        "  <dict>\n"
        "    <key>Hour</key>\n"
        f"    <integer>{hour}</integer>\n"
        "    <key>Minute</key>\n"
        f"    <integer>{minute}</integer>\n"
        "  </dict>\n"
        "  <key>StandardOutPath</key>\n"
        f"  <string>{escape(str(log_path))}</string>\n"
        "  <key>StandardErrorPath</key>\n"
        f"  <string>{escape(str(log_path))}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )


def generate_systemd_service(
    athenaeum_bin: Path,
    store: StorageFacade,
    key_source: KeySource,
    *,
    log_path: Path,
) -> str:
    return _systemd_service(athenaeum_bin, store.directory(), key_source, log_path=log_path)


def _systemd_service(
    athenaeum_bin: Path,
    run_dir: Path,
    key_source: KeySource,
    *,
    log_path: Path,
) -> str:
    # Per systemd.exec(5) `Environment=`: "If you need to assign a value
    # containing spaces ... put quotes around the WHOLE ASSIGNMENT" -- a
    # quote mark may only open an item at its start (systemd.syntax(7)), so
    # `NAME="value with space"` is NOT recognized the way shell quoting
    # would read it; only `"NAME=value with space"` is.
    env_lines = "".join(
        f"Environment={_systemd_quote(f'{name}={value}')}\n"
        for name, value in key_source.env.items()
    )
    return (
        "[Unit]\n"
        "Description=Athenaeum librarian compile "
        "(generated by `athenaeum schedule install` -- do not edit by hand)\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"{env_lines}"
        f"ExecStart={_systemd_quote(str(athenaeum_bin))} run --path "
        f"{_systemd_quote(str(run_dir))}\n"
        # StandardOutput=/StandardError= take the ENTIRE rest of the line
        # verbatim as a single path (systemd.exec(5) -- unlike ExecStart=/
        # Environment= above, this setting is not word-split), so a space
        # in `log_path` is already safe here and quoting it would instead
        # make the literal quote characters part of the path.
        f"StandardOutput=append:{log_path}\n"
        f"StandardError=append:{log_path}\n"
    )


def generate_systemd_timer(*, hour: int, minute: int) -> str:
    return (
        "[Unit]\n"
        f"Description=Daily schedule for {SYSTEMD_UNIT_NAME}.service "
        "(generated by `athenaeum schedule install` -- do not edit by hand)\n\n"
        "[Timer]\n"
        f"OnCalendar=*-*-* {hour:02d}:{minute:02d}:00\n"
        "Persistent=true\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def generate_cron_line(
    athenaeum_bin: Path,
    store: StorageFacade,
    key_source: KeySource,
    *,
    hour: int,
    minute: int,
    log_path: Path,
) -> str:
    return _cron_line(
        athenaeum_bin, store.directory(), key_source, hour=hour, minute=minute, log_path=log_path
    )


def _cron_line(
    athenaeum_bin: Path,
    run_dir: Path,
    key_source: KeySource,
    *,
    hour: int,
    minute: int,
    log_path: Path,
) -> str:
    # Unlike the systemd generator above, this line is handed to `/bin/sh`
    # by cron -- POSIX shell quoting applies, so `shlex.quote` (not
    # `_systemd_quote`) is correct here. `shlex.quote` only adds quotes when
    # a token isn't already shell-safe, so a plain path with no spaces
    # renders unchanged.
    env_prefix = "".join(f"{name}={shlex.quote(value)} " for name, value in key_source.env.items())
    return (
        f"{minute} {hour} * * * {env_prefix}{shlex.quote(str(athenaeum_bin))} run "
        f"--path {shlex.quote(str(run_dir))} >> {shlex.quote(str(log_path))} 2>&1 "
        f"# {CRON_TAG}"
    )


class CrontabReadError(RuntimeError):
    """``crontab -l`` failed for a reason other than "no crontab for user", so
    what the crontab holds is unknown (athenaeum#4200)."""


def _split_crontab(text: str) -> list[str]:
    """The lines of a crontab, exactly: rejoined with ``\\n`` they give it back."""
    return text.removesuffix("\n").split("\n") if text else []


def _read_crontab_for_write(loader: LoaderFn) -> tuple[list[str], bool]:
    """``(lines, had_no_crontab)``; raises :class:`CrontabReadError` when the
    crontab could not be read."""
    result = loader(["crontab", "-l"], None)
    if result.returncode == 0:
        return _split_crontab(result.stdout), False
    if "no crontab for" in result.output.lower():
        return [], True
    raise CrontabReadError(
        f"`crontab -l` exited {result.returncode}: {result.output.strip()[:500]} "
        "-- the crontab was left as it was"
    )


# ---------------------------------------------------------------------------
# Orchestration.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InstallResult:
    platform: Platform
    paths: tuple[Path, ...]
    loader_returncode: int
    loader_output: str
    #: The ``athenaeum`` binary the generated unit runs (athenaeum#2583) --
    #: ``install`` surfaces it so a mismatch with the operator's expectation
    #: is visible.
    athenaeum_bin: Path | None = None
    #: The orphaned systemd timer stamp ``install`` deleted before enabling the
    #: timer (athenaeum#2721), or ``None`` when there was none to clear.
    cleared_stamp: Path | None = None


@dataclass(frozen=True)
class RemoveResult:
    platform: Platform
    removed_paths: tuple[Path, ...]
    loader_returncode: int
    loader_output: str
    had_schedule: bool
    #: Run logs / log directory deleted by ``remove`` (athenaeum#2596).
    removed_logs: tuple[Path, ...] = ()
    #: True when the cron backend deleted the (otherwise empty) crontab.
    crontab_deleted: bool = False


def _clear_orphaned_systemd_stamp(
    home: Path, *, honour_xdg: bool, units_installed: bool
) -> Path | None:
    """Delete a timer stamp no installed schedule owns (athenaeum#2721).

    ``remove`` clears the ``Persistent=true`` stamp since athenaeum#2707, but a
    schedule removed by 0.25.0 or earlier left it behind with no unit files,
    and a fresh ``install`` that enabled the timer over it would fire a
    "missed" compile at once. With no athenaeum unit file on disk there is no
    schedule the stamp could belong to, so it is unlinked before the timer is
    enabled. When a unit file IS installed (a reinstall over a live schedule)
    the stamp is the live timer's own state and is left alone.

    Returns the deleted path, or ``None`` when nothing was deleted.
    """
    if units_installed:
        return None
    stamp_path = _systemd_timer_stamp_path(home, honour_xdg=honour_xdg)
    if _unlink_if_present(_host_file("schedule_systemd_stamp", home, honour_xdg=honour_xdg)):
        return stamp_path
    return None


def install(
    store: StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    home: Path | None = None,
    hour: int = DEFAULT_HOUR,
    minute: int = DEFAULT_MINUTE,
    loader: LoaderFn | None = None,
    platform_override: Platform | None = None,
    athenaeum_bin: Path | None = None,
) -> InstallResult:
    """Generate the platform's unit, write it, and invoke the loader (issue
    athenaeum#2304 AC1). Raises :class:`NoKeySourceError` (AC3) before
    writing anything when no key source resolves.

    **Systemd timer stamp (athenaeum#2721):** with no athenaeum unit file
    installed, a leftover ``Persistent=true`` stamp (left by a 0.25.0-or-older
    ``remove``) is deleted before the timer is enabled, so the fresh schedule
    does not fire a stale catch-up run. The deleted path is reported as
    :attr:`InstallResult.cleared_stamp`."""
    knowledge_dir = store.directory()
    from athenaeum.config_core import DEFAULT_CACHE_DIR, resolve_cache_dir

    loader_fn = loader or _default_loader
    resolved_home = local.probe((home or Path.home()).expanduser()).resolved
    resolved_cache_dir = local.probe(resolve_cache_dir(cache_dir)).resolved
    key_source = resolve_key_source(config, resolved_cache_dir)  # may raise NoKeySourceError
    # athenaeum#2584: the unit must run against the same cache directory the
    # key was read from. Embedded only when it is not the default, so a
    # default install's unit is unchanged.
    if resolved_cache_dir != local.probe(DEFAULT_CACHE_DIR.expanduser()).resolved:
        key_source = replace(
            key_source, env={**key_source.env, "ATHENAEUM_CACHE_DIR": str(resolved_cache_dir)}
        )
    plat = platform_override or detect_platform()
    bin_path = athenaeum_bin or resolve_athenaeum_binary()
    # The unit embeds the store's root with any symlink resolved (athenaeum#3919).
    run_dir = local.probe(knowledge_dir.expanduser()).resolved

    if plat == "launchd":
        plist_path = _launchd_plist_path(resolved_home)
        log_path = _launchd_log_path(resolved_home)
        content = _launchd_plist(
            bin_path,
            run_dir,
            key_source,
            hour=hour,
            minute=minute,
            log_path=log_path,
        )
        _host_file("schedule_launchd_plist", resolved_home).write(content)
        result = loader_fn(["launchctl", "load", "-w", str(plist_path)], None)
        return InstallResult(plat, (plist_path,), result.returncode, result.output, bin_path)

    if plat == "systemd":
        service_path = _systemd_service_path(resolved_home)
        timer_path = _systemd_timer_path(resolved_home)
        log_path = _state_log_path(resolved_home)
        cleared_stamp = _clear_orphaned_systemd_stamp(
            resolved_home,
            honour_xdg=home is None,
            units_installed=(
                _is_file(_host_file("schedule_systemd_service", resolved_home))
                or _is_file(_host_file("schedule_systemd_timer", resolved_home))
            ),
        )
        # Finding athenaeum#2408 review (HIGH): `StandardOutput=append:` does
        # not create a missing directory -- without this, the unit fails
        # every run on a fresh host. `_write` already does the equivalent
        # `mkdir(parents=True, exist_ok=True)` for the unit files themselves
        # (via `atomic_write_text`); the log path needs the same treatment
        # explicitly since nothing else ever opens it for writing here.
        local.host_dir("schedule_state_dir", home=resolved_home).ensure()
        _host_file("schedule_systemd_service", resolved_home).write(
            _systemd_service(bin_path, run_dir, key_source, log_path=log_path)
        )
        _host_file("schedule_systemd_timer", resolved_home).write(
            generate_systemd_timer(hour=hour, minute=minute)
        )
        reload_result = loader_fn(["systemctl", "--user", "daemon-reload"], None)
        enable_result = loader_fn(
            ["systemctl", "--user", "enable", "--now", f"{SYSTEMD_UNIT_NAME}.timer"], None
        )
        rc = enable_result.returncode or reload_result.returncode
        return InstallResult(
            plat,
            (service_path, timer_path),
            rc,
            reload_result.output + enable_result.output,
            bin_path,
            cleared_stamp,
        )

    # cron
    listed, had_no_crontab = _read_crontab_for_write(loader_fn)  # may refuse
    log_path = _state_log_path(resolved_home)
    # Finding athenaeum#2408 review (HIGH): the shell's own `>> {log_path}`
    # redirect fails if the directory is missing, same reasoning as the
    # systemd branch above.
    local.host_dir("schedule_state_dir", home=resolved_home).ensure()
    marker = _host_file("schedule_no_prior_crontab", resolved_home)
    if had_no_crontab and not marker.probe().exists:
        # athenaeum#2596: the user had no crontab before this install --
        # remember it so `remove` can delete the crontab it would leave empty.
        marker.write("athenaeum created this user's crontab\n")
    existing = [line for line in listed if CRON_TAG not in line]
    new_line = _cron_line(
        bin_path, run_dir, key_source, hour=hour, minute=minute, log_path=log_path
    )
    new_text = "\n".join([*existing, new_line]) + "\n"
    result = loader_fn(["crontab", "-"], new_text)
    return InstallResult(plat, (), result.returncode, result.output, bin_path)


def _remove_logs(
    home: Path, plat: Platform, *, keep_marker: bool = False
) -> tuple[Path, ...]:
    """Delete the run log(s) ``install`` / the scheduled run created
    (athenaeum#2596). Only athenaeum's own files are touched: the specific log
    path (and the no-prior-crontab marker), then the Linux log directory only
    if that leaves it empty. ``~/Library/Logs`` and ``~/.local/state`` are
    shared directories and are never removed."""
    removed: list[Path] = []
    if plat == "launchd":
        candidates = [(_launchd_log_path(home), "schedule_launchd_log")]
        log_dir = None
    else:
        candidates = [(_state_log_path(home), "schedule_run_log")]
        if not keep_marker:
            candidates.append(
                (_no_prior_crontab_marker_path(home), "schedule_no_prior_crontab")
            )
        log_dir = _state_log_path(home).parent
    for path, kind in candidates:
        if _unlink_if_present(_host_file(kind, home)):
            removed.append(path)
    if log_dir is not None:
        state_dir = local.host_dir("schedule_state_dir", home=home)
        if state_dir.probe().is_dir and state_dir.remove_if_empty():
            removed.append(log_dir)
    return tuple(removed)


def remove(
    *,
    home: Path | None = None,
    loader: LoaderFn | None = None,
    platform_override: Platform | None = None,
    keep_logs: bool = False,
) -> RemoveResult:
    """Unload and delete everything ``install`` wrote, plus what the schedule
    left behind (issue athenaeum#2304 AC1, athenaeum#2596). Idempotent:
    removing an already-absent schedule is a successful no-op
    (``had_schedule=False``), not an error. A crontab that cannot be read raises
    :class:`CrontabReadError` before anything is changed (athenaeum#4200).

    **Logs (athenaeum#2596):** unless *keep_logs*, ``remove`` also deletes the
    run log (macOS ``~/Library/Logs/athenaeum-run.log``; Linux
    ``<state>/athenaeum/schedule-run.log``) and the Linux log directory when
    it is left empty. Other files in that directory are never touched.

    **Cron (athenaeum#2596):** only the tagged line is removed. If that leaves
    the crontab empty AND ``install`` recorded that the user had no crontab
    before, the crontab is deleted (``crontab -r``); otherwise it is left with
    exactly the remaining entries (an empty one when the install predates the
    marker).

    **Systemd timer stamp (athenaeum#2707):** the ``Persistent=true`` timer's
    last-trigger stamp is cleared with ``systemctl --user clean --what=state``
    and, if that is unavailable or fails, unlinked directly -- so a later
    ``install`` does not inherit a stale "missed run" and fire at once.
    """
    loader_fn = loader or _default_loader
    resolved_home = local.probe((home or Path.home()).expanduser()).resolved
    plat = platform_override or detect_platform()

    if plat == "launchd":
        plist_path = _launchd_plist_path(resolved_home)
        plist = _host_file("schedule_launchd_plist", resolved_home)
        had = _is_file(plist)
        if not had:
            return RemoveResult(plat, (), 0, "", False)
        result = loader_fn(["launchctl", "unload", str(plist_path)], None)
        plist.remove()
        logs: tuple[Path, ...] = () if keep_logs else _remove_logs(resolved_home, plat)
        return RemoveResult(plat, (plist_path,), result.returncode, result.output, True, logs)

    if plat == "systemd":
        service_path = _systemd_service_path(resolved_home)
        timer_path = _systemd_timer_path(resolved_home)
        service = _host_file("schedule_systemd_service", resolved_home)
        timer = _host_file("schedule_systemd_timer", resolved_home)
        had = _is_file(service) or _is_file(timer)
        if not had:
            return RemoveResult(plat, (), 0, "", False)
        disable_result = loader_fn(
            ["systemctl", "--user", "disable", "--now", f"{SYSTEMD_UNIT_NAME}.timer"], None
        )
        # athenaeum#2707: the timer is `Persistent=true`, so systemd keeps a
        # last-trigger stamp that outlives the unit files. `clean` deletes it
        # (it needs the unit still loaded and inactive -- hence after
        # `disable --now`, before the unlink). Best-effort: systemd < 247 has
        # no `clean` for timers, and a failure here must not fail `remove`,
        # so its exit code is not folded into `rc`; the unlink below is the
        # fallback either way.
        loader_fn(
            ["systemctl", "--user", "clean", "--what=state", f"{SYSTEMD_UNIT_NAME}.timer"],
            None,
        )
        stamp_path = _systemd_timer_stamp_path(resolved_home, honour_xdg=home is None)
        stamp = _host_file("schedule_systemd_stamp", resolved_home, honour_xdg=home is None)
        removed = []
        for path, host_file in ((service_path, service), (timer_path, timer), (stamp_path, stamp)):
            if _unlink_if_present(host_file):
                removed.append(path)
        reload_result = loader_fn(["systemctl", "--user", "daemon-reload"], None)
        rc = disable_result.returncode or reload_result.returncode
        logs = () if keep_logs else _remove_logs(resolved_home, plat)
        return RemoveResult(
            plat,
            tuple(removed),
            rc,
            disable_result.output + reload_result.output,
            True,
            logs,
        )

    # cron
    existing, _ = _read_crontab_for_write(loader_fn)
    had = any(CRON_TAG in line for line in existing)
    if not had:
        return RemoveResult(plat, (), 0, "", False)
    filtered = [line for line in existing if CRON_TAG not in line]
    marker = _host_file("schedule_no_prior_crontab", resolved_home)
    delete_crontab = _is_file(marker) and not any(line.strip() for line in filtered)
    if delete_crontab:
        result = loader_fn(["crontab", "-r"], None)
    else:
        new_text = "\n".join(filtered) + ("\n" if filtered else "")
        result = loader_fn(["crontab", "-"], new_text)
    if result.returncode != 0:
        # The line is still there, so keep the logs and the marker too.
        return RemoveResult(plat, (), result.returncode, result.output, True)
    # The interval unit (athenaeum#4163) shares the marker: keep it while that
    # line remains, so removing it later can still delete the emptied crontab.
    keep_marker = any(INTERVAL_CRON_TAG in line for line in filtered)
    if keep_logs:
        # The marker is athenaeum's own bookkeeping, not a log: once the
        # schedule is gone it is stale either way.
        if _is_file(marker) and not keep_marker:
            marker.remove()
        logs = ()
    else:
        logs = _remove_logs(resolved_home, plat, keep_marker=keep_marker)
    return RemoveResult(plat, (), result.returncode, result.output, True, logs, delete_crontab)


# ---------------------------------------------------------------------------
# Read-only status, for `athenaeum doctor` (issue athenaeum#2304 AC4).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScheduleStatus:
    #: ``None`` when it cannot be told (an unreadable crontab, athenaeum#4200).
    scheduled: bool | None
    platform: Platform | None
    detail: str


def status(
    *,
    home: Path | None = None,
    loader: LoaderFn | None = None,
    platform_override: Platform | None = None,
) -> ScheduleStatus:
    """Read-only: does a schedule this module would recognize exist right
    now (issue athenaeum#2304 AC4)? Never writes anything -- the cron branch
    only LISTS the crontab (``crontab -l``)."""
    resolved_home = local.probe((home or Path.home()).expanduser()).resolved
    try:
        plat = platform_override or detect_platform()
    except UnsupportedPlatformError as exc:
        return ScheduleStatus(False, None, str(exc))

    if plat == "launchd":
        plist_path = _launchd_plist_path(resolved_home)
        if _is_file(_host_file("schedule_launchd_plist", resolved_home)):
            return ScheduleStatus(True, plat, f"launchd plist present at {plist_path}")
        return ScheduleStatus(False, plat, f"no launchd plist at {plist_path}")

    if plat == "systemd":
        timer_path = _systemd_timer_path(resolved_home)
        if _is_file(_host_file("schedule_systemd_timer", resolved_home)):
            return ScheduleStatus(True, plat, f"systemd timer present at {timer_path}")
        return ScheduleStatus(False, plat, f"no systemd timer at {timer_path}")

    # cron
    try:
        existing, _ = _read_crontab_for_write(loader or _default_loader)
    except CrontabReadError as exc:
        return ScheduleStatus(None, plat, f"unknown: {exc}")
    if any(CRON_TAG in line for line in existing):
        return ScheduleStatus(True, plat, f"crontab entry present (tagged {CRON_TAG!r})")
    return ScheduleStatus(False, plat, "no athenaeum-managed crontab entry found")


__all__ = [
    "CRON_TAG",
    "CrontabReadError",
    "DEFAULT_HOUR",
    "DEFAULT_MINUTE",
    "InstallResult",
    "KeySource",
    "LoaderFn",
    "LoaderResult",
    "NoKeySourceError",
    "Platform",
    "RemoveResult",
    "ScheduleStatus",
    "UnsupportedPlatformError",
    "detect_platform",
    "generate_cron_line",
    "generate_launchd_plist",
    "generate_systemd_service",
    "generate_systemd_timer",
    "install",
    "remove",
    "resolve_athenaeum_binary",
    "resolve_key_source",
    "status",
]
