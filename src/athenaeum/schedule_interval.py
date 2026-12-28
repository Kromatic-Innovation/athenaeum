# SPDX-License-Identifier: Apache-2.0
"""The periodic ``athenaeum ingest --if-triggered`` schedule (athenaeum#4163).

A second unit beside the nightly one in :mod:`athenaeum.schedule`, installed only
on request (``athenaeum schedule install --interval``). The generated unit runs
the ``athenaeum`` command line directly: there is no launcher script, so nothing
in it can import athenaeum internals.

**Keys.** The LLM key is read by the tick, only after a trigger has fired
(:func:`resolve_tick_key`, called by ``ingest``): from the output of the key
command given at install time, or from the cached ``config.env``. One exception,
matching the nightly unit: a key in the installer's process environment that is
not the cached one could never be seen by a scheduled tick, so it is written into
the unit (owner-only for launchd and systemd).

**What is remembered.** The unit's name is the operator's choice, so ``install``
writes a small record (platform and name, no secret) that ``remove`` and
``doctor`` read.

Layering: L4 domain/pipeline, like :mod:`athenaeum.schedule`.
"""

from __future__ import annotations

import json
import plistlib
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import schedule
from athenaeum.storage import local

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

DEFAULT_EVERY_MINUTES = 30
#: Deadline embedded for a tick's ingest. Below the 3600s the nightly ``run``
#: waits for the run lock, so a long tick cannot make the nightly run give up.
DEFAULT_MAX_RUNTIME_SECONDS = 2700
DEFAULT_LAUNCHD_NAME = "com.athenaeum.ingest"
DEFAULT_UNIT_NAME = "athenaeum-ingest"
CRON_TAG = schedule.INTERVAL_CRON_TAG
KEY_COMMAND_TIMEOUT_SECONDS = 60

_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")


class IntervalScheduleError(RuntimeError):
    """``install`` refuses the request; the message says why."""


class KeyResolutionError(RuntimeError):
    """A fired tick could not obtain the LLM key. Never carries the key."""


# ---------------------------------------------------------------------------
# Tick-time key resolution.
# ---------------------------------------------------------------------------


def resolve_tick_key(cache_dir: Path | None, key_command: str | None) -> str:
    """The API key for a fired tick whose environment has none.

    With *key_command*, its stripped standard output is the key and the cache is
    not consulted; otherwise the key cached in ``<cache_dir>/config.env``.
    """
    if key_command is None:
        from athenaeum.config_core import resolve_cache_dir

        directory = resolve_cache_dir(cache_dir)
        key = schedule._read_cached_config_env(directory).get("ANTHROPIC_API_KEY")
        if not key:
            raise KeyResolutionError(
                "no ANTHROPIC_API_KEY in the environment or in "
                f"{directory / 'config.env'}"
            )
        return key
    # The command's standard output is the secret: it never goes into a message.
    try:
        proc = local.run(
            shlex.split(key_command),
            capture_output=True,
            text=True,
            check=False,
            timeout=KEY_COMMAND_TIMEOUT_SECONDS,
        )
    except local.TimeoutExpired as exc:
        raise KeyResolutionError(
            f"key command did not finish in {KEY_COMMAND_TIMEOUT_SECONDS}s"
        ) from exc
    except (OSError, ValueError, local.LocalRefusal) as exc:
        raise KeyResolutionError(f"key command could not be run: {exc}") from exc
    if proc.returncode != 0:
        raise KeyResolutionError(
            f"key command exited {proc.returncode}: {proc.stderr.strip()[-500:]}"
        )
    # Counted, never quoted: every line may be part of a secret.
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise KeyResolutionError("key command printed nothing")
    if len(lines) > 1:
        raise KeyResolutionError("key command must print exactly one line")
    return lines[0]


# ---------------------------------------------------------------------------
# Generators: pure string building.
# ---------------------------------------------------------------------------


def generate_launchd_plist(
    name: str, command: list[str], env: dict[str, str], *, every_minutes: int, log_path: Path
) -> str:
    payload = {
        "Label": name,
        "ProgramArguments": command,
        "EnvironmentVariables": env,
        "StartInterval": every_minutes * 60,
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
    }
    return plistlib.dumps(payload, sort_keys=False).decode("utf-8")


def generate_systemd_service(command: list[str], env: dict[str, str], *, log_path: Path) -> str:
    env_lines = "".join(
        f"Environment={schedule._systemd_quote(f'{k}={v}')}\n" for k, v in env.items()
    )
    # `$` starts a variable expansion in ExecStart=; `$$` is a literal one.
    exec_start = " ".join(schedule._systemd_quote(arg).replace("$", "$$") for arg in command)
    return (
        "[Unit]\n"
        "Description=Athenaeum triggered ingest "
        "(generated by `athenaeum schedule install` -- do not edit by hand)\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        # 75: the run lock was held, or the deadline left work for later.
        "SuccessExitStatus=75\n"
        f"{env_lines}"
        f"ExecStart={exec_start}\n"
        f"StandardOutput=append:{log_path}\n"
        f"StandardError=append:{log_path}\n"
    )


def generate_systemd_timer(name: str, *, every_minutes: int) -> str:
    return (
        "[Unit]\n"
        f"Description=Interval schedule for {name}.service "
        "(generated by `athenaeum schedule install` -- do not edit by hand)\n\n"
        "[Timer]\n"
        f"OnActiveSec={every_minutes}min\n"
        f"OnUnitActiveSec={every_minutes}min\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def cron_schedule(every_minutes: int) -> str:
    """The five cron time fields for *every_minutes*, or refuse: cron cannot
    express an even spacing for every number."""
    if 1 <= every_minutes < 60 and 60 % every_minutes == 0:
        return f"*/{every_minutes} * * * *"
    hours, rest = divmod(every_minutes, 60)
    if rest == 0 and 1 <= hours <= 24 and 24 % hours == 0:
        return "0 0 * * *" if hours == 24 else f"0 */{hours} * * *"
    raise IntervalScheduleError(
        f"cron cannot run evenly every {every_minutes} minutes; use a divisor of 60, "
        "or a whole number of hours that divides 24"
    )


def generate_cron_line(
    name: str, command: list[str], env: dict[str, str], *, every_minutes: int, log_path: Path
) -> str:
    env_prefix = "".join(f"{k}={shlex.quote(v)} " for k, v in env.items())
    line = (
        f"{env_prefix}{shlex.join(command)} >> {shlex.quote(str(log_path))} 2>&1 "
        f"# {CRON_TAG} {name}"
    )
    # An unescaped `%` ends the command in a crontab.
    return f"{cron_schedule(every_minutes)} {line}".replace("%", "\\%")


# ---------------------------------------------------------------------------
# The record of what was installed.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Record:
    platform: schedule.Platform
    name: str


def _resolved_home(home: Path | None) -> Path:
    return local.probe((home or Path.home()).expanduser()).resolved


def read_record(home: Path | None = None) -> Record | None:
    """What was installed, or ``None`` when nothing is recorded.

    A record that is there but cannot be read raises
    :class:`IntervalScheduleError`: taking it for "nothing" would orphan the unit.
    """
    resolved_home = _resolved_home(home)
    path, record = _host_file("schedule_interval_record", resolved_home)
    if not record.probe().is_file:
        return None
    unreadable = IntervalScheduleError(
        f"the interval schedule record {path} cannot be read; remove the unit it "
        "was installed for by hand, then delete the record"
    )
    try:
        data = json.loads((record.read() or b"").decode("utf-8"))
        platform, name = data["platform"], data["name"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise unreadable from exc
    if platform not in ("launchd", "systemd", "cron") or not _NAME_RE.fullmatch(str(name)):
        raise unreadable
    return Record(platform, name)


def _host_file(kind: str, home: Path, name: str | None = None) -> tuple[Path, local.HostFile]:
    """The path (for messages and the units) and the host file of *kind* under *home*."""
    relpath = local.kind(kind).relpath
    if name is not None:
        relpath = relpath.replace("{key}", name)
    return home / relpath, local.host_file(kind, home=home, key=name)


def _unit_files(record: Record, home: Path) -> list[tuple[Path, local.HostFile]]:
    kinds = {
        "launchd": ("schedule_interval_launchd_plist",),
        "systemd": ("schedule_interval_systemd_service", "schedule_interval_systemd_timer"),
        "cron": (),
    }[record.platform]
    return [_host_file(kind, home, record.name) for kind in kinds]


def _log_file(platform: schedule.Platform, home: Path) -> tuple[Path, local.HostFile]:
    kind = "schedule_interval_launchd_log" if platform == "launchd" else "schedule_interval_log"
    return _host_file(kind, home)


# ---------------------------------------------------------------------------
# Install / remove / status.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InstallResult:
    platform: schedule.Platform
    name: str
    paths: tuple[Path, ...]
    athenaeum_bin: Path
    loader_returncode: int
    loader_output: str
    #: True when the key itself had to be written into the unit.
    key_embedded: bool = False


def _key_setup(
    config: dict[str, Any] | None, cache_dir: Path, key_command: str | None
) -> tuple[dict[str, str], list[str]]:
    """(unit environment, extra ``ingest`` arguments) for the key source."""
    if key_command is None:
        source = schedule.resolve_key_source(config, cache_dir)  # may refuse
        if source.kind != "api_key":
            return dict(source.env), []
        cached = schedule._read_cached_config_env(cache_dir).get("ANTHROPIC_API_KEY")
        if source.env["ANTHROPIC_API_KEY"] == cached:
            return {}, ["--key-from-cache"]
        return dict(source.env), []

    from athenaeum.provider import ProviderConfigError, resolve_provider

    try:
        provider = resolve_provider(config)
    except ProviderConfigError as exc:
        raise IntervalScheduleError(str(exc)) from exc
    if provider != "api":
        raise IntervalScheduleError(
            f"--key-command supplies an API key, but llm.provider is {provider}"
        )
    try:
        argv = shlex.split(key_command)
        local.check_argv(argv)
    except (ValueError, local.LocalRefusal) as exc:
        raise IntervalScheduleError(
            f"--key-command cannot be run: {exc}. Put a shell pipeline in an "
            "executable script and name the script."
        ) from exc
    # A scheduled job has a minimal PATH, so the program is named in full.
    program = local.which(argv[0], executable=True)
    if program is None:
        raise IntervalScheduleError(f"--key-command: {argv[0]!r} is not an executable")
    argv[0] = str(Path(program).absolute())
    return {}, ["--key-command", shlex.join(argv)]


def install(
    store: StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    home: Path | None = None,
    every_minutes: int = DEFAULT_EVERY_MINUTES,
    name: str | None = None,
    key_command: str | None = None,
    max_runtime: int = DEFAULT_MAX_RUNTIME_SECONDS,
    loader: schedule.LoaderFn | None = None,
    platform_override: schedule.Platform | None = None,
    athenaeum_bin: Path | None = None,
) -> InstallResult:
    """Write the interval unit and load it, replacing any this module installed.

    The generated command is given the store's root as ``--path``, as the nightly
    unit is. A unit file of the chosen name that this module did not install is
    refused, never overwritten.

    Raises before writing anything on a bad interval or name, or when no key
    source resolves.
    """
    from athenaeum.config_core import DEFAULT_CACHE_DIR, resolve_cache_dir

    loader_fn = loader or schedule._default_loader
    resolved_home = _resolved_home(home)
    plat = platform_override or schedule.detect_platform()
    name = name or (DEFAULT_LAUNCHD_NAME if plat == "launchd" else DEFAULT_UNIT_NAME)
    if not _NAME_RE.fullmatch(name):
        raise IntervalScheduleError(
            f"unit name {name!r} must be 1-128 characters of [A-Za-z0-9._-], "
            "starting with a letter, digit or underscore"
        )
    if name.lower() in (schedule.LAUNCHD_LABEL, schedule.SYSTEMD_UNIT_NAME):
        raise IntervalScheduleError(f"unit name {name!r} belongs to the nightly run")
    if schedule.CRON_TAG in name:
        # The nightly crontab line is found by this text.
        raise IntervalScheduleError(f"unit name {name!r} may not contain {schedule.CRON_TAG!r}")
    if every_minutes < 1:
        raise IntervalScheduleError("the interval must be at least 1 minute")
    if plat == "cron":
        cron_schedule(every_minutes)  # refuse before anything is touched

    resolved_cache_dir = local.probe(resolve_cache_dir(cache_dir)).resolved
    env, key_args = _key_setup(config, resolved_cache_dir, key_command)
    key_embedded = "ANTHROPIC_API_KEY" in env
    if resolved_cache_dir != local.probe(DEFAULT_CACHE_DIR.expanduser()).resolved:
        env["ATHENAEUM_CACHE_DIR"] = str(resolved_cache_dir)
    if max_runtime > 0:
        env["ATHENAEUM_MAX_RUNTIME"] = str(max_runtime)
    bin_path = athenaeum_bin or schedule.resolve_athenaeum_binary()
    run_dir = local.probe(store.directory().expanduser()).resolved
    # `--wait 0`: a tick that finds the lock held gives up at once and the next
    # tick tries again, so ticks never queue ahead of the nightly run.
    command = [
        str(bin_path),
        "ingest",
        "--if-triggered",
        "--path",
        str(run_dir),
        "--wait",
        "0",
        *key_args,
    ]

    record = Record(plat, name)
    previous = read_record(resolved_home)
    if previous != record:
        for path, unit in _unit_files(record, resolved_home):
            found = unit.probe()
            if found.exists or found.is_symlink:
                raise IntervalScheduleError(
                    f"{path} exists and athenaeum did not install it; move it away "
                    "or choose another --unit-name"
                )
    if plat == "cron":
        schedule._read_crontab_for_write(loader_fn)  # refuse before anything is touched
    # A reinstall under another name or backend must not leave the old unit running.
    if previous is not None and previous != record:
        remove(home=resolved_home, loader=loader_fn, keep_logs=True)

    log_path, _ = _log_file(plat, resolved_home)
    local.host_dir("schedule_state_dir", home=resolved_home).ensure()
    local.host_file("schedule_interval_record", home=resolved_home).write(
        json.dumps({"platform": plat, "name": name}) + "\n"
    )
    units = _unit_files(record, resolved_home)
    paths = tuple(path for path, _ in units)

    if plat == "launchd":
        ((plist_path, plist),) = units
        if plist.probe().is_file:
            loader_fn(["launchctl", "unload", str(plist_path)], None)
        plist.write(
            generate_launchd_plist(
                name, command, env, every_minutes=every_minutes, log_path=log_path
            )
        )
        result = loader_fn(["launchctl", "load", "-w", str(plist_path)], None)
        returncode, output = result.returncode, result.output
    elif plat == "systemd":
        service, timer = units[0][1], units[1][1]
        service.write(generate_systemd_service(command, env, log_path=log_path))
        timer.write(generate_systemd_timer(name, every_minutes=every_minutes))
        reload = loader_fn(["systemctl", "--user", "daemon-reload"], None)
        enable = loader_fn(["systemctl", "--user", "enable", f"{name}.timer"], None)
        # restart, not `enable --now`: a running timer must pick up a new interval.
        start = loader_fn(["systemctl", "--user", "restart", f"{name}.timer"], None)
        returncode = start.returncode or enable.returncode or reload.returncode
        output = reload.output + enable.output + start.output
    else:
        listed, had_no_crontab = schedule._read_crontab_for_write(loader_fn)
        marker = local.host_file("schedule_no_prior_crontab", home=resolved_home)
        if had_no_crontab and not marker.probe().exists:
            marker.write("athenaeum created this user's crontab\n")
        existing = [line for line in listed if CRON_TAG not in line]
        line = generate_cron_line(
            name, command, env, every_minutes=every_minutes, log_path=log_path
        )
        result = loader_fn(["crontab", "-"], "\n".join([*existing, line]) + "\n")
        returncode, output = result.returncode, result.output
    return InstallResult(plat, name, paths, bin_path, returncode, output, key_embedded)


def remove(
    *,
    home: Path | None = None,
    loader: schedule.LoaderFn | None = None,
    keep_logs: bool = False,
) -> schedule.RemoveResult | None:
    """Unload and delete what :func:`install` wrote; ``None`` if nothing is recorded."""
    loader_fn = loader or schedule._default_loader
    resolved_home = _resolved_home(home)
    record = read_record(resolved_home)
    if record is None:
        return None
    plat = record.platform
    removed: list[Path] = []
    logs: list[Path] = []
    crontab_deleted = False
    marker = local.host_file("schedule_no_prior_crontab", home=resolved_home)

    if plat == "cron":
        existing, _ = schedule._read_crontab_for_write(loader_fn)
        filtered = [line for line in existing if CRON_TAG not in line]
        returncode, output = 0, ""
        if len(filtered) != len(existing):
            crontab_deleted = marker.probe().is_file and not any(x.strip() for x in filtered)
            if crontab_deleted:
                result = loader_fn(["crontab", "-r"], None)
            else:
                text = "\n".join(filtered) + ("\n" if filtered else "")
                result = loader_fn(["crontab", "-"], text)
            returncode, output = result.returncode, result.output
            if returncode != 0:
                # The line is still there, so keep the record, logs and marker.
                return schedule.RemoveResult(plat, (), returncode, output, True)
        # The marker is shared with the nightly line: keep it while that remains.
        if not any(schedule.CRON_TAG in line for line in filtered):
            if marker.probe().is_file:
                marker.remove()
    else:
        units = _unit_files(record, resolved_home)
        returncode, output = 0, ""
        if plat == "launchd":
            ((plist_path, plist),) = units
            if plist.probe().is_file:
                result = loader_fn(["launchctl", "unload", str(plist_path)], None)
                returncode, output = result.returncode, result.output
        elif any(unit.probe().is_file for _, unit in units):
            result = loader_fn(
                ["systemctl", "--user", "disable", "--now", f"{record.name}.timer"], None
            )
            returncode, output = result.returncode, result.output
        for path, unit in units:
            if unit.probe().is_file:
                unit.remove()
                removed.append(path)
        if plat == "systemd":
            loader_fn(["systemctl", "--user", "daemon-reload"], None)

    if not keep_logs:
        log_path, log = _log_file(plat, resolved_home)
        if log.probe().is_file:
            log.remove()
            logs.append(log_path)
    local.host_file("schedule_interval_record", home=resolved_home).remove()
    state_dir = local.host_dir("schedule_state_dir", home=resolved_home)
    if state_dir.probe().is_dir:
        state_dir.remove_if_empty()
    return schedule.RemoveResult(
        plat, tuple(removed), returncode, output, True, tuple(logs), crontab_deleted
    )


@dataclass(frozen=True)
class IntervalStatus:
    #: ``None`` when it cannot be told (an unreadable crontab, athenaeum#4200).
    installed: bool | None
    loaded: bool
    detail: str


def status(
    *, home: Path | None = None, loader: schedule.LoaderFn | None = None
) -> IntervalStatus:
    """Read-only. The platform loader is asked only when a unit is recorded."""
    loader_fn = loader or schedule._default_loader
    resolved_home = _resolved_home(home)
    try:
        record = read_record(resolved_home)
    except IntervalScheduleError as exc:
        return IntervalStatus(False, False, str(exc))
    if record is None:
        return IntervalStatus(False, False, "not installed")
    label = f"{record.platform} unit {record.name!r}"
    if record.platform == "cron":
        try:
            lines, _ = schedule._read_crontab_for_write(loader_fn)
        except schedule.CrontabReadError as exc:
            return IntervalStatus(None, False, f"{label} is in an unknown state: {exc}")
        present = any(CRON_TAG in line for line in lines)
        loaded = present
    else:
        present = all(unit.probe().is_file for _, unit in _unit_files(record, resolved_home))
        argv = (
            ["launchctl", "list", record.name]
            if record.platform == "launchd"
            else ["systemctl", "--user", "is-active", f"{record.name}.timer"]
        )
        loaded = present and loader_fn(argv, None).returncode == 0
    if not present:
        return IntervalStatus(False, False, f"{label} is recorded but its unit is missing")
    state = "installed and loaded" if loaded else "installed but NOT loaded"
    return IntervalStatus(True, loaded, f"{label} is {state}")
