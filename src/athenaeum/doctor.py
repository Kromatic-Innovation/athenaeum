# SPDX-License-Identifier: Apache-2.0
"""``athenaeum doctor`` — read-only install health check (issue athenaeum#2298).

Install failures are silent today: the shipped hook commands end in
``2>/dev/null || true``, a missing credential degrades topic extraction to a
regex fallback with its only warning discarded (see
``docs/guides/troubleshooting.md``'s "Claude Code auth" section), and
``athenaeum test-mcp`` only exercises a scratch directory, never the
operator's real install (see ``README.md``'s Quick start). This module is the
one place that checks every link of a REAL install and names the fix for
anything broken, so a user does not have to grep logs or run the pipeline by
hand to find out.

**Contract:** :func:`run_checks` returns one :class:`CheckResult` per link
named in the issue (package version, interpreter version, MCP registration,
hook presence, LLM key mode, search index, last compile time), plus
:func:`check_page_relations` (issue athenaeum#2535 AC7: the count of
one-sided parent/child page relation pairs) and :func:`check_storage_layout`
(issue athenaeum#3674: a pending ``athenaeum storage migrate``) and
:func:`check_wiki_folder` (athenaeum#4341: a ``wiki/`` that is a link), each in one of
these states:

- ``"ok"`` -- healthy, or (package version only) nothing to report.
- ``"fail"`` -- broken; ``detail`` says what is wrong and ``fix`` names the
  command or doc that fixes it. At least one ``"fail"`` makes
  :func:`exit_code` return non-zero (issue athenaeum#2298 AC2).
- ``"warn"`` -- first-run setup not done yet ("setup pending": MCP not
  registered, hooks not wired, no API key, no search index built) or
  another non-breaking note; ``fix`` names the command that finishes setup.
  Never flips the exit code (issue athenaeum#2906). Present-but-broken state
  (unparseable config, a hook whose target is missing, a corrupt index,
  a bad provider) is still ``"fail"``.
- ``"skip"`` -- cannot be determined right now and that is NOT a failure
  (the package-version check when offline, or on any network error/timeout
  — issue athenaeum#2298 AC5). A ``"skip"`` never flips the exit code.

**Read-only, by construction (issue athenaeum#2298 AC5).** Every check here
reads existing state -- ``athenaeum.yaml``, the cache dir, ``~/.claude``'s
``settings.json`` / ``.claude.json``, environment variables, PyPI's public
JSON API -- and never writes to the knowledge directory or to Claude Code's
own config. No check here calls ``athenaeum.init``-style scaffolding, builds
an index, or touches a lock file. ``tests/test_doctor.py`` asserts the
knowledge root's file set and mtimes are unchanged after a full
:func:`run_checks` call, which is the only honest proof of this contract.

**One small function per check** (the issue's own Plan item), each reading
the SAME config/cache-dir/Claude-config-dir seams the hooks and the MCP
server already resolve through (:mod:`athenaeum.config`,
:mod:`athenaeum.provider`, :mod:`athenaeum.search`,
:mod:`athenaeum.run_summary_log`) rather than a parallel implementation of
any of them.

**Key-mode decision (issue athenaeum#2298, orchestrator ruling):** the regex
fallback is a FAIL, not a warn-and-pass. The issue's own motivation names
this exact failure mode ("a missing key degrades topic extraction to a
regex with its only warning discarded") as the silent failure users need
made visible -- a plain "OK, regex mode" would repeat the same silence this
command exists to end.

Layering: L4 domain/pipeline. Imports :mod:`athenaeum.config` (L2),
:mod:`athenaeum.provider` (L3), :mod:`athenaeum.search` (L3),
:mod:`athenaeum.run_summary_log` (L2), and (issue athenaeum#2535)
:mod:`athenaeum.page_relations` (L3) -- all function-local/deferred inside
each check (matching every other best-effort/advisory reader's own
discipline, e.g. :mod:`athenaeum.status`) -- plus :mod:`athenaeum`'s own
``__version__`` (a PEP 562 attribute access, not a submodule import, so it
creates no graph edge at all; see ``tests/test_import_graph_acyclic.py``'s
``_athenaeum_targets``). Nothing above L4 imports this module.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import shlex
import sqlite3
import sys
import time
import urllib.request
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from athenaeum.clock import parse_ts_utc
from athenaeum.config import parse_config_env
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    dir_view,
    has_repository,
    local,
    offline_git,
    rules_configured,
)

if TYPE_CHECKING:
    from athenaeum.schedule import LoaderFn
    from athenaeum.status import WikiPages
    from athenaeum.storage import DirView, StorageFacade

#: One check's outcome state (issue athenaeum#2298 AC2/AC5).
Status = Literal["ok", "warn", "fail", "skip"]

#: Injectable PyPI-JSON fetch: (url, timeout_seconds) -> raw response bytes.
#: Tests substitute this so no real network call is ever made (mirrors
#: :data:`athenaeum.decision_provider.Transport`'s same injection shape).
FetchFn = Callable[[str, float], bytes]


@dataclass(frozen=True)
class CheckResult:
    """One named link's health (issue athenaeum#2298 AC1-AC2)."""

    name: str
    status: Status
    detail: str
    #: The command or doc that fixes this check. Always set when
    #: ``status == "fail"`` (AC2); unset ("") otherwise.
    fix: str = ""

    def __post_init__(self) -> None:
        # Every row can name a file, and a file name can hold anything.
        lines = self.name == "class_value_routing"  # prints YAML over several lines
        for field_name in ("detail", "fix"):
            object.__setattr__(self, field_name, _printable(getattr(self, field_name), lines))


def _printable(text: str, lines: bool = False) -> str:
    """*text* with every character that does not print written as an escape, so a file
    name can neither start a line of its own nor stop the report from being written."""
    return "".join(
        c if c.isprintable() or (lines and c == "\n") else c.encode("unicode_escape").decode()
        for c in text
    )


# ---------------------------------------------------------------------------
# Where a fix hint points (athenaeum#3393): a package user has no repository
# checkout, so a hint never prints a repository-relative path. A shipped
# example is named at its installed location; a document that is not in the
# wheel is named by URL, built from the package metadata.
# ---------------------------------------------------------------------------

#: Used only when the installed distribution's metadata carries no
#: ``Documentation`` / ``Homepage`` project URL (a broken or vendored install).
_FALLBACK_HOMEPAGE = "https://github.com/Kromatic-Innovation/athenaeum"


def _project_url(label: str) -> str | None:
    """The ``[project.urls]`` entry *label* from the installed metadata."""
    from importlib.metadata import PackageNotFoundError, metadata

    try:
        entries = metadata("athenaeum").get_all("Project-URL") or []
    except (PackageNotFoundError, OSError):
        return None
    for entry in entries:
        name, _, url = entry.partition(",")
        if name.strip().lower() == label.lower() and url.strip():
            return url.strip().rstrip("/")
    return None


def _homepage_url() -> str:
    return _project_url("Homepage") or _FALLBACK_HOMEPAGE


def docs_url(page: str) -> str:
    """URL of *page* (a path under the repository's ``docs/`` directory, with an
    optional ``#anchor``), from the ``Documentation`` project URL."""
    base = _project_url("Documentation") or f"{_homepage_url()}/blob/main/docs"
    return f"{base}/{page}"


def example_path(*parts: str) -> str:
    """Where the shipped example *parts* (under ``examples/``) is on this machine.

    The wheel carries ``examples/`` inside the package; an editable install
    does not, so a source checkout's own ``examples/`` is next. When neither
    exists, the example's URL in the repository is returned instead.
    """
    import importlib.resources

    candidates = [
        Path(str(importlib.resources.files("athenaeum").joinpath("examples", *parts))),
        Path(__file__).parent.parent.parent.joinpath("examples", *parts),
    ]
    for candidate in candidates:
        if local.probe(candidate).exists:
            return str(candidate)
    return f"{_homepage_url()}/blob/main/examples/{'/'.join(parts)}"


# ---------------------------------------------------------------------------
# Shared resolution helpers -- read-only, no new state.
# ---------------------------------------------------------------------------


def default_claude_config_dir() -> Path:
    """Resolve the Claude Code config home, honoring ``CLAUDE_CONFIG_DIR``.

    Mirrors :func:`athenaeum.transcript_verify.default_projects_root`'s own
    resolution (``CLAUDE_CONFIG_DIR`` relocates the whole ``~/.claude`` tree)
    rather than re-deriving a third copy of the same precedence -- this
    module just does not import that one (it lives one layer up, L3-ish by
    its own docstring, and the identical two-line body is cheaper to repeat
    than to pull the module in for).
    """
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(env).expanduser() if env else Path.home() / ".claude"


def _read_cached_config_env(cache_dir: Path) -> dict[str, str]:
    """Read-only parse of ``<cache_dir>/config.env`` into a plain dict.

    Deliberately does NOT mutate ``os.environ`` -- unlike
    :func:`athenaeum.claude_code_adapter._load_config_env` and
    :func:`athenaeum._cmd_audit._load_cache_config_env` (each already a
    documented duplicate of the other, per those modules' own docstrings),
    this third reader stays side-effect-free because a diagnostic command
    must never change the process's own environment as a side effect of
    being run. ``KEY=VALUE`` lines only; blank lines and ``#``-comments are
    skipped; a missing or unreadable file returns ``{}``.
    """
    try:
        raw = local.secret("config_env", cache_dir=cache_dir).read()
        if raw is None:
            return {}
        text = raw.decode("utf-8")
    except (OSError, local.LocalRefusal):
        return {}
    return parse_config_env(text)


# ---------------------------------------------------------------------------
# Check 1: package version against the latest PyPI release.
# ---------------------------------------------------------------------------

_PYPI_URL = "https://pypi.org/pypi/athenaeum/json"
_PYPI_TIMEOUT_DEFAULT = 3.0


def _default_fetch(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.read()


def check_package_version(
    *, fetch: FetchFn | None = None, timeout: float = _PYPI_TIMEOUT_DEFAULT
) -> CheckResult:
    """Installed version vs. the latest PyPI release (issue athenaeum#2298 AC1/AC5).

    Offline, or on ANY network/parse failure, this is ``"skip"`` -- never
    ``"fail"`` -- so :func:`run_checks` works offline (AC5) and a flaky
    network never makes an otherwise-healthy install look broken. A
    successful comparison is always ``"ok"``: being a release behind is
    reported for visibility, not treated as a broken link -- the PATCH digit
    moves on every merge to ``develop`` (see ``README.md``'s Quick start),
    so flagging drift as a failure would make every install but the one
    built seconds ago "fail" doctor for no actionable reason.
    """
    from athenaeum import __version__ as installed_version

    fetch_fn = fetch or _default_fetch
    try:
        raw = fetch_fn(_PYPI_URL, timeout)
        payload = json.loads(raw)
        latest = str(payload["info"]["version"])
    except Exception as exc:  # noqa: BLE001 — any failure here is "skip", never "fail"
        return CheckResult(
            name="package_version",
            status="skip",
            detail=(
                f"could not reach PyPI to check the latest release "
                f"({exc.__class__.__name__}); running {installed_version}"
            ),
        )
    if latest == installed_version:
        detail = f"running {installed_version} (latest)"
    else:
        detail = f"running {installed_version}; latest release is {latest}"
    return CheckResult(name="package_version", status="ok", detail=detail)


# ---------------------------------------------------------------------------
# Check 2: interpreter version.
# ---------------------------------------------------------------------------

#: README's own Quick start floor: "Requires Python 3.13+".
MIN_PYTHON = (3, 13)


def check_interpreter_version(
    version_info: tuple[int, int, int] | None = None,
) -> CheckResult:
    """Running interpreter against the documented 3.13+ floor (issue athenaeum#2298 AC1).

    *version_info* is injectable (defaults to the real ``sys.version_info``)
    so a test can exercise the below-floor branch without needing a second
    interpreter — mirrors :func:`check_package_version`'s ``fetch``
    injection for the same reason.
    """
    major, minor, micro = version_info if version_info is not None else sys.version_info[:3]
    version_str = f"{major}.{minor}.{micro}"
    if (major, minor) >= MIN_PYTHON:
        return CheckResult(
            name="interpreter", status="ok", detail=f"Python {version_str}"
        )
    return CheckResult(
        name="interpreter",
        status="fail",
        detail=(
            f"Python {version_str} is below the required "
            f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}+"
        ),
        fix=(
            f"reinstall under Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ — see "
            f"the Quick start at {_homepage_url()}#quick-start"
        ),
    )


# ---------------------------------------------------------------------------
# The Claude Code plugin (athenaeum#4374): it registers the MCP server and the
# hooks itself, so neither shows in ``.claude.json`` or ``settings.json``.
# ---------------------------------------------------------------------------

_PLUGIN_NAME = "athenaeum"


@dataclass(frozen=True)
class PluginInstall:
    """What Claude Code's own files say about the athenaeum plugin here."""

    #: ``athenaeum@<marketplace>`` ids that are installed and switched on.
    enabled: tuple[str, ...] = ()
    #: The ids that are installed and switched off.
    disabled: tuple[str, ...] = ()


def _read_json_object(path: Path) -> dict[str, Any]:
    """*path* as a JSON object; empty when missing, unreadable or anything else."""
    if not local.probe(path).is_file:
        return {}
    try:
        data = json.loads(_claude_file(path).read().decode("utf-8"))
    except (OSError, local.LocalRefusal, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _default_project_dir() -> Path:
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())


def _settings_paths(claude_config_dir: Path, project_dir: Path) -> list[Path]:
    """The user, project and local settings files, lowest precedence first."""
    candidates = [
        claude_config_dir / "settings.json",
        project_dir / ".claude" / "settings.json",
        project_dir / ".claude" / "settings.local.json",
    ]
    return list(dict.fromkeys(candidates))


def find_plugin_install(
    claude_config_dir: Path, *, project_dir: Path | None = None
) -> PluginInstall:
    """The athenaeum plugin, from any marketplace, as Claude Code records it.

    A plugin counts when ``plugins/installed_plugins.json`` records it for the
    user or for *project_dir*, and ``enabledPlugins`` names it. Local settings
    win over project settings, which win over user settings. A missing or
    broken file records nothing.
    """
    project = local.probe(project_dir or _default_project_dir()).resolved
    switched: dict[str, bool] = {}
    for path in _settings_paths(claude_config_dir, project):
        entries = _read_json_object(path).get("enabledPlugins")
        if not isinstance(entries, dict):
            continue
        for plugin_id, on in entries.items():
            if plugin_id.partition("@")[0] == _PLUGIN_NAME and isinstance(on, bool):
                switched[plugin_id] = on

    root = os.environ.get("CLAUDE_CODE_PLUGIN_CACHE_DIR")
    plugins_dir = Path(root).expanduser() if root else claude_config_dir / "plugins"
    recorded = _read_json_object(plugins_dir / "installed_plugins.json").get("plugins")
    if not isinstance(recorded, dict):
        return PluginInstall()

    def applies_here(entry: object) -> bool:
        if not isinstance(entry, dict):
            return False
        if entry.get("scope") in ("user", "managed"):
            return True
        where = entry.get("projectPath")
        return isinstance(where, str) and local.probe(Path(where)).resolved == project

    here = {
        plugin_id: on
        for plugin_id, on in switched.items()
        if isinstance(recorded.get(plugin_id), list)
        and any(applies_here(entry) for entry in recorded[plugin_id])
    }
    return PluginInstall(
        enabled=tuple(sorted(i for i, on in here.items() if on)),
        disabled=tuple(sorted(i for i, on in here.items() if not on)),
    )


def _with_disabled_plugin(result: CheckResult, plugin: PluginInstall | None) -> CheckResult:
    """A "setup pending" *result*, saying first that a switched-off plugin is there."""
    if plugin is None or not plugin.disabled or result.status != "warn":
        return result
    plugin_id = plugin.disabled[0]
    return CheckResult(
        name=result.name,
        status="warn",
        detail=f"{result.detail}; the athenaeum plugin ({plugin_id}) is installed but disabled",
        fix=f"turn the plugin on with `claude plugin enable {plugin_id}`",
    )


# ---------------------------------------------------------------------------
# Check 3: MCP server registered.
# ---------------------------------------------------------------------------

_MCP_FIX = "claude mcp add --scope user athenaeum -- athenaeum serve --path ~/knowledge"


def _mcp_candidate_paths(claude_config_dir: Path, home: Path | None) -> list[Path]:
    """Ordered, de-duplicated candidate ``.claude.json`` locations (issue
    athenaeum#2594).

    Real Claude Code installs write the user-scope MCP registration to
    EITHER of two places depending on version: inside the (possibly
    ``CLAUDE_CONFIG_DIR``-relocated) config directory this module already
    checked (``<claude_config_dir>/.claude.json``), or -- measured on
    Claude Code 2.1.325 with no ``CLAUDE_CONFIG_DIR`` set -- at the plain
    home-level path (``<home>/.claude.json``, a sibling of ``.claude/``,
    not a child of it). Checking only the first location means a correct
    ``claude mcp add --scope user`` run on the second kind of install
    reports FAIL with a fix that is the exact command the user just ran.
    Both can exist at once, and then either may hold the registration:
    :func:`_check_mcp_entry` reads them in this order. Neither existing is the
    genuine "not registered" case (AC2).
    """
    resolved_home = (home if home is not None else Path.home()).expanduser()
    candidates = [claude_config_dir / ".claude.json", resolved_home / ".claude.json"]
    deduped: list[Path] = []
    for candidate in candidates:
        if candidate not in deduped:
            deduped.append(candidate)
    return deduped


def _claude_file(path: Path) -> local.Export:
    """A file of a Claude Code configuration directory, read-only (athenaeum#3257)."""
    return local.host_dir("claude_settings", root=path.parent).file(path.name)


def check_mcp_registered(
    claude_config_dir: Path,
    *,
    home: Path | None = None,
    plugin: PluginInstall | None = None,
) -> CheckResult:
    """The ``mcp`` check: an enabled athenaeum plugin (*plugin*) provides the
    server; a registration by hand beside it is a second server and a warning.
    Without the plugin, :func:`_check_mcp_entry` decides.
    """
    result = _check_mcp_entry(claude_config_dir, home=home)
    if plugin is None or not plugin.enabled:
        return _with_disabled_plugin(result, plugin)
    provided = f"provided by the athenaeum plugin ({plugin.enabled[0]})"
    if result.status == "fail":
        return result
    if result.status == "ok":
        return CheckResult(
            name="mcp",
            status="warn",
            detail=f"{provided}, and also {result.detail}: two athenaeum servers run",
            fix="remove the one added by hand: claude mcp remove --scope user athenaeum",
        )
    return CheckResult(name="mcp", status="ok", detail=f"athenaeum MCP server {provided}")


def _check_mcp_entry(claude_config_dir: Path, *, home: Path | None) -> CheckResult:
    """Whether ``athenaeum`` is registered under ``.claude.json``'s
    ``mcpServers`` (issue athenaeum#2298 AC1, extended by athenaeum#2594 to
    search both locations real Claude Code versions write it to), per the
    registration the README's Quick start and ``examples/claude-code/README.md``
    both document. ``home`` mirrors :func:`check_schedule_state`'s own
    injection -- the same real-home concept, defaulting to the real home
    directory when not given.

    With the default configuration directory every file that exists is read until
    one has the entry. With a relocated one (``CLAUDE_CONFIG_DIR``) Claude Code
    does not read the home-level file, so it counts only when the directory has
    no ``.claude.json`` of its own.
    """
    candidates = _mcp_candidate_paths(claude_config_dir, home)
    found = [p for p in candidates if local.probe(p).is_file]
    if claude_config_dir.expanduser() != candidates[-1].parent / ".claude":
        found = found[:1]
    if not found:
        locations = " or ".join(str(p) for p in candidates)
        return CheckResult(
            name="mcp",
            status="warn",
            detail=f"setup pending: no {locations} found",
            fix=_MCP_FIX,
        )
    for claude_json_path in found:
        try:
            data = json.loads(_claude_file(claude_json_path).read().decode("utf-8"))
        except (OSError, local.LocalRefusal, json.JSONDecodeError) as exc:
            return CheckResult(
                name="mcp",
                status="fail",
                detail=f"{claude_json_path} could not be parsed as JSON: {exc}",
                fix=f"fix the JSON syntax in {claude_json_path}",
            )
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if isinstance(servers, dict) and "athenaeum" in servers:
            return CheckResult(
                name="mcp",
                status="ok",
                detail=f"athenaeum MCP server registered in {claude_json_path}",
            )
    return CheckResult(
        name="mcp",
        status="warn",
        detail=(
            "setup pending: no 'athenaeum' entry under mcpServers in "
            + " or ".join(str(p) for p in found)
        ),
        fix=_MCP_FIX,
    )


# ---------------------------------------------------------------------------
# Check 4: hooks present -- registered AND their target actually exists
# (issue athenaeum#2298 AC4's counter-example: presence in settings.json alone
# must not pass).
# ---------------------------------------------------------------------------

#: Basenames of the shipped example hook scripts / the packaged adapter
#: console script -- matched case-sensitively against a hook command's first
#: token's basename. Combined with the ``"athenaeum"`` substring check below
#: so a custom install directory (not the docs' suggested
#: ``~/.claude/hooks/athenaeum/``) is still recognized.
_KNOWN_HOOK_BASENAMES = frozenset(
    {
        "session-start-recall.sh",
        "wiki-context-inject.sh",
        "user-prompt-recall.sh",
        "pre-compact-save.sh",
        "rebuild-index.sh",
        "stop-hook-validate.sh",
        "athenaeum-claude-hook",
    }
)

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

def _hooks_fix(settings_path: Path) -> str:
    return (
        f"merge {example_path('claude-code', 'settings-snippet.json')} into "
        f"{settings_path} — see {docs_url('guides/sidecar.md')}"
    )


def _iter_hook_commands(settings: dict) -> list[tuple[str, str]]:
    """``(event_name, command)`` pairs from a parsed ``settings.json``'s
    ``hooks`` block, tolerating any malformed/missing nesting level."""
    out: list[tuple[str, str]] = []
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return out
    for event, entries in hooks.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            inner = entry.get("hooks")
            if not isinstance(inner, list):
                continue
            for hook in inner:
                if not isinstance(hook, dict):
                    continue
                command = hook.get("command")
                if isinstance(command, str) and command.strip():
                    out.append((str(event), command))
    return out


def _is_athenaeum_hook(command: str) -> bool:
    if "athenaeum" in command.lower():
        return True
    target = _resolve_hook_target(command)
    if target is None:
        return False
    return Path(target).name in _KNOWN_HOOK_BASENAMES


#: Interpreters whose first non-flag argument is the script they run, so a
#: ``bash /path/to/hook.sh`` command resolves to the script rather than to
#: ``bash`` (which always exists, and would hide a missing script).
_SHELL_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_INTERPRETERS = _SHELL_INTERPRETERS | {"python", "python3", "node"}

#: Interpreter options that consume the next word as their value, so that
#: value is never mistaken for the script (``bash -o pipefail <script>``).
_OPTIONS_WITH_VALUE = frozenset(
    {"-o", "+o", "-O", "+O", "--rcfile", "--init-file", "-W", "-X", "-r", "--require"}
)

#: Non-shell interpreter options whose value is inline code, not a file:
#: ``python3 -c '...'``, ``node -e '...'``. The interpreter is the only
#: on-disk target such a command has.
_INLINE_CODE_OPTIONS = frozenset({"-c", "-m", "-e", "--eval", "-p", "--print"})

#: Shell control operators that separate one simple command from the next.
_SHELL_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "|&", ";;", "(", ")"})

#: Stands in for a ``$(...)`` / backtick command substitution, so the words
#: inside it (``jq -r ...``) are never read as the hook command's own words.
_CMDSUB_PLACEHOLDER = "__athenaeum_cmdsub__"

#: Leading words that wrap the real command rather than being it.
_COMMAND_PREFIXES = frozenset({"nohup", "env", "command", "time", "exec"})


def _strip_command_substitutions(command: str) -> str:
    """Replace every ``$(...)`` and backtick substitution with a placeholder
    word, respecting quotes and nested parentheses.

    ``shlex`` knows nothing about command substitution: it splits
    ``SID=$(jq -r '.x')`` into ``SID=$(jq``, ``-r`` and so on, which is how
    the flag ``-r`` used to be reported as the hook's script path
    (athenaeum#3021). A single-quoted ``$(`` is literal text and is kept.
    """
    out: list[str] = []
    i = 0
    n = len(command)
    quote: str | None = None
    while i < n:
        ch = command[i]
        if quote == "'":
            out.append(ch)
            if ch == "'":
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(command[i : i + 2])
            i += 2
            continue
        if ch == "$" and command.startswith("$(", i):
            depth = 0
            j = i + 1
            inner_quote: str | None = None
            while j < n:
                c = command[j]
                if inner_quote:
                    if c == inner_quote:
                        inner_quote = None
                elif c in "'\"":
                    inner_quote = c
                elif c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            out.append(_CMDSUB_PLACEHOLDER)
            i = j + 1
            continue
        if ch == "`":
            end = command.find("`", i + 1)
            out.append(_CMDSUB_PLACEHOLDER)
            i = n if end == -1 else end + 1
            continue
        if ch == '"':
            quote = None if quote == '"' else '"'
        elif ch == "'" and quote is None:
            quote = "'"
        out.append(ch)
        i += 1
    return "".join(out)


def _split_simple_commands(command: str) -> list[list[str]]:
    """Split a hook command into its simple commands (word lists), on the
    shell control operators ``;``, ``&&``, ``||``, ``|``, ``&`` and
    parentheses. Newlines separate commands too."""
    text = _strip_command_substitutions(command).replace("\n", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    # ``shlex.split`` (what this check used before) disables comments; keep
    # that, so a ``#`` inside a word (``--tag=#x``) never truncates the rest.
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = text.split()
    commands: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in _SHELL_SEPARATORS:
            if current:
                commands.append(current)
            current = []
            continue
        current.append(token)
    if current:
        commands.append(current)
    return commands


def _simple_command_target(words: list[str]) -> str | None:
    """The script/binary one simple command invokes, or ``None`` when it
    cannot be read with confidence.

    Skips leading wrappers (``nohup``, ``env``) and ``KEY=VALUE``
    assignments; looks through an interpreter (``bash script.sh``) to its
    script; stops at a redirection. Never returns a word that starts with
    ``-`` -- a flag is never a hook target.
    """
    i = 0
    while i < len(words):
        word = words[i]
        if word in _COMMAND_PREFIXES or _ENV_ASSIGN_RE.match(word):
            i += 1
            continue
        if word.startswith("-") and i > 0 and words[i - 1] == "env":
            i += 1  # ``env -i FOO=bar cmd``
            continue
        break
    if i >= len(words):
        return None
    head = words[i]
    if head.startswith("-") or head == _CMDSUB_PLACEHOLDER or head[:1] in "<>":
        return None
    if Path(head).name not in _INTERPRETERS:
        return head
    rest = words[i + 1 :]
    is_shell = Path(head).name in _SHELL_INTERPRETERS
    command_string_next = False
    j = 0
    while j < len(rest):
        word = rest[j]
        if word in _OPTIONS_WITH_VALUE:
            j += 2  # the option and its value
            continue
        if is_shell and word.startswith("-") and not word.startswith("--") and "c" in word[1:]:
            # ``bash -c '<cmd>'`` / ``bash -lc '<cmd>'``: the first operand
            # is a command string, resolved as a hook command of its own.
            command_string_next = True
            j += 1
            continue
        if not is_shell and word in _INLINE_CODE_OPTIONS:
            return head
        if word.startswith("-") or word.startswith("+"):
            j += 1
            continue
        if word == _CMDSUB_PLACEHOLDER or word[:1] in "<>":
            return None
        if command_string_next:
            return _resolve_hook_target(word)
        return word
    # A bare ``bash`` with no script argument reads its script from stdin.
    return head


def _references_athenaeum(target: str) -> bool:
    return "athenaeum" in target.lower() or Path(target).name in _KNOWN_HOOK_BASENAMES


def _resolve_hook_target(command: str) -> str | None:
    """The script/binary a hook ``command`` string invokes.

    A plain command resolves to its first real word, skipping a leading
    ``nohup`` and any ``KEY=VALUE`` env assignment, and looking through an
    interpreter (``bash script.sh``) to the script it runs.

    A compound command (``;``, ``&&``, ``||``, ``|``, ``&``, ``$(...)``) is
    split into simple commands and each is resolved separately
    (athenaeum#3021). The target is the one that references an athenaeum
    hook script or console entry point; failing that, the single simple
    command whose target is a path. Returns ``None`` when the target cannot
    be determined with confidence -- including an empty command. A word
    starting with ``-`` is never returned.
    """
    simple = _split_simple_commands(command)
    targets = [t for t in (_simple_command_target(w) for w in simple) if t is not None]
    if not targets:
        return None
    if len(simple) == 1:
        return targets[0]
    athenaeum_targets = [t for t in targets if _references_athenaeum(t)]
    if athenaeum_targets:
        return athenaeum_targets[0]
    path_targets = [t for t in targets if "/" in t]
    if len(path_targets) == 1:
        return path_targets[0]
    return None


def _hook_target_exists(target: str) -> bool:
    expanded = Path(target).expanduser()
    if expanded.is_absolute() or "/" in target:
        return local.probe(expanded).exists
    # A bare command name (no path component) resolves via PATH, same as the
    # shell would resolve it.
    return local.which(target, executable=True) is not None


#: The events the plugin's ``hooks.json`` handles, and the commands that do the
#: same work when also registered by hand (the hook scripts, the packaged
#: adapter and the lifecycle subcommands of the settings snippet). A compile at
#: session end is not one of them.
_PLUGIN_HOOK_EVENTS = frozenset({"SessionStart", "UserPromptSubmit", "PreCompact"})
_PLUGIN_HOOK_RE = re.compile(
    r"(session-start-recall\.sh|wiki-context-inject\.sh|user-prompt-recall\.sh"
    r"|pre-compact-save\.sh|athenaeum-claude-hook"
    r"|athenaeum-claude-lifecycle[\"']?\s+(index-check|sidecar|precompact))"
)


def check_hooks_present(
    claude_config_dir: Path,
    *,
    plugin: PluginInstall | None = None,
    project_dir: Path | None = None,
) -> CheckResult:
    """The ``hooks`` check. An enabled athenaeum plugin (*plugin*) provides the
    hooks; the same hooks also registered by hand, in user, project or local
    settings, run twice and are a warning. Without the plugin,
    :func:`_check_hand_hooks` decides.
    """
    if plugin is None or not plugin.enabled:
        return _with_disabled_plugin(_check_hand_hooks(claude_config_dir), plugin)
    user_settings = claude_config_dir / "settings.json"
    doubled: dict[str, list[str]] = {}
    broken: list[str] = []
    project = local.probe(project_dir or _default_project_dir()).resolved
    for path in _settings_paths(claude_config_dir, project):
        for event, command in _iter_hook_commands(_read_json_object(path)):
            found = _PLUGIN_HOOK_RE.search(command)
            if event in _PLUGIN_HOOK_EVENTS and found:
                doubled.setdefault(str(path), []).append(f"{event}: {found.group(1)}")
            elif path == user_settings and _is_athenaeum_hook(command):
                target = _resolve_hook_target(command)
                if target is not None and not _hook_target_exists(target):
                    broken.append(f"{event} -> {target}")
    provided = f"provided by the athenaeum plugin ({plugin.enabled[0]})"
    if broken:
        return CheckResult(
            name="hooks",
            status="fail",
            detail=f"hooks are {provided}, but registered hook target(s) are not "
            "found on disk: " + "; ".join(broken),
            fix=f"remove or repair those entries in {user_settings}",
        )
    if doubled:
        listed = "; ".join(f"{', '.join(v)} in {path}" for path, v in doubled.items())
        return CheckResult(
            name="hooks",
            status="warn",
            detail=f"hooks are {provided}, and also registered by hand, so they "
            f"run twice: {listed}",
            fix="remove those hook entries from the settings file(s) named above; "
            "keep the plugin",
        )
    if local.probe(user_settings).is_file and not _is_json(user_settings):
        return _check_hand_hooks(claude_config_dir)
    return CheckResult(name="hooks", status="ok", detail=f"athenaeum hooks {provided}")


def _is_json(path: Path) -> bool:
    try:
        json.loads(_claude_file(path).read().decode("utf-8"))
    except (OSError, local.LocalRefusal, ValueError, RecursionError):
        return False
    return True


def _check_hand_hooks(claude_config_dir: Path) -> CheckResult:
    """Athenaeum hooks are registered AND every registered target actually
    exists on disk (issue athenaeum#2298 AC1/AC4).

    AC4's counter-example is exactly the ``missing`` branch below: a hook
    entry fully present in ``settings.json`` whose target file does not
    exist on disk fails this check -- presence in settings alone is never
    sufficient.
    """
    settings_path = claude_config_dir / "settings.json"
    fix = _hooks_fix(settings_path)
    if not local.probe(settings_path).is_file:
        return CheckResult(
            name="hooks",
            status="warn",
            detail=f"setup pending: no Claude Code settings file found at {settings_path}",
            fix=fix,
        )
    try:
        settings = json.loads(_claude_file(settings_path).read().decode("utf-8"))
    except (OSError, local.LocalRefusal, json.JSONDecodeError) as exc:
        return CheckResult(
            name="hooks",
            status="fail",
            detail=f"{settings_path} could not be parsed as JSON: {exc}",
            fix=f"fix the JSON syntax in {settings_path}",
        )
    if not isinstance(settings, dict):
        settings = {}

    commands = [
        (event, command)
        for event, command in _iter_hook_commands(settings)
        if _is_athenaeum_hook(command)
    ]
    if not commands:
        return CheckResult(
            name="hooks",
            status="warn",
            detail=f"setup pending: no athenaeum hook commands registered in {settings_path}",
            fix=fix,
        )

    missing: list[str] = []
    undetermined: list[str] = []
    for event, command in commands:
        target = _resolve_hook_target(command)
        if target is None:
            # Not knowing the target is not evidence it is missing
            # (athenaeum#3021): a false FAIL sends a new user to re-copy
            # scripts that are already in place.
            undetermined.append(f"{event} -> {command}")
        elif not _hook_target_exists(target):
            missing.append(f"{event} -> {target}")
    if missing:
        return CheckResult(
            name="hooks",
            status="fail",
            detail="registered hook target(s) not found on disk: "
            + "; ".join(missing),
            fix=f"re-copy the scripts from {example_path('claude-code')} to the "
            "directory settings.json references, fix the path, or register "
            f"the packaged commands in {example_path('claude-code', 'settings-snippet.json')} "
            f"instead — see {docs_url('guides/sidecar.md')}",
        )
    if undetermined:
        return CheckResult(
            name="hooks",
            status="warn",
            detail="could not determine hook target from a compound shell "
            "command: " + "; ".join(undetermined),
            fix="check that the script each command runs exists, or register "
            f"the script directly as the hook command — see {docs_url('guides/sidecar.md')}",
        )
    return CheckResult(
        name="hooks",
        status="ok",
        detail=f"{len(commands)} athenaeum hook command(s) registered, all targets present",
    )


# ---------------------------------------------------------------------------
# Check 5: LLM key mode -- API key / Claude Code login / regex fallback.
# ---------------------------------------------------------------------------

def _api_key_section() -> str:
    """Where "Supplying an API key" is documented, as an existing path."""
    return f'the "Supplying an API key" section of {example_path("claude-code", "README.md")}'


def _api_key_fix() -> str:
    return f"supply an API key, or set llm.provider: claude-cli — see {_api_key_section()}"


_LOGIN_FIX = "run `claude` and `/login`, or set ANTHROPIC_API_KEY"

#: Seconds allowed for ``claude auth status`` (a local read, no model call).
_LOGIN_PROBE_TIMEOUT = 20


def _claude_login_missing() -> bool:
    """True only when ``claude auth status`` positively reports no login.

    The same free probe ``import-memory`` uses (a local read; it never makes a
    billed model call). A probe that cannot answer (timeout, spawn error,
    unparseable output) is NOT treated as a missing login: a flaky probe must
    not turn a working login into a FAIL.
    """
    binary = os.environ.get("ATHENAEUM_CLAUDE_CLI_BIN") or "claude"
    try:
        proc = local.run(
            [binary, "auth", "status"],
            capture_output=True,
            text=True,
            timeout=_LOGIN_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, local.SubprocessError, local.LocalRefusal):
        return False
    if proc.returncode != 0:
        return True
    try:
        status = json.loads(proc.stdout or "")
    except json.JSONDecodeError:
        return False
    return isinstance(status, dict) and status.get("loggedIn") is False


def check_key_mode(
    config: dict[str, object] | None, cache_dir: Path
) -> CheckResult:
    """Which mode topic extraction (and every other LLM call) actually runs
    in: an Anthropic API key, the ambient Claude Code subscription login, or
    the regex fallback (issue athenaeum#2298 AC1).

    Resolved through the SAME seam :mod:`athenaeum.query_topics` calls
    (:func:`athenaeum.provider.resolve_provider` for the ``"topic"`` knob,
    the knob the recall hook actually routes through) rather than a second
    guess at which provider is active.

    **A missing credential is a WARN ("setup pending"), never "ok"
    (issue athenaeum#2906, superseding the athenaeum#2298 ruling that made
    it a FAIL).** A fresh install has not had a key supplied yet; that is
    first-run setup, not breakage, so it must not exit non-zero. It still
    surfaces loudly (the regex fallback is named, with the fix). The same
    holds for the shipped ``llm.provider: claude-cli`` default when the
    ``claude`` binary or login is not there yet. An unrecognised
    ``llm.provider`` value stays a FAIL.
    """
    from athenaeum.provider import ProviderConfigError, preflight_provider, resolve_provider

    try:
        provider = resolve_provider(config, knob="topic")
    except ProviderConfigError as exc:
        return CheckResult(
            name="key_mode",
            status="fail",
            detail=str(exc),
            fix="fix llm.provider / llm.providers.topic in athenaeum.yaml",
        )

    if provider == "claude-cli":
        error = preflight_provider("claude-cli")
        if error is None and _claude_login_missing():
            return CheckResult(
                name="key_mode",
                status="warn",
                detail=(
                    "setup pending: llm.provider=claude-cli but Claude Code is not logged in "
                    "(`claude auth status` reports no login); compiles cannot run"
                ),
                fix=_LOGIN_FIX,
            )
        if error is None:
            return CheckResult(
                name="key_mode",
                status="ok",
                detail="llm.provider=claude-cli; Claude Code login confirmed",
            )
        return CheckResult(
            name="key_mode",
            status="warn",
            detail=(
                "setup pending: llm.provider=claude-cli but the `claude` binary is not on "
                "PATH; compiles cannot run"
            ),
            fix=error,
        )

    # provider == "api"
    cached_env = _read_cached_config_env(cache_dir)
    key = os.environ.get("ANTHROPIC_API_KEY") or cached_env.get("ANTHROPIC_API_KEY")
    if key:
        return CheckResult(
            name="key_mode",
            status="ok",
            detail="ANTHROPIC_API_KEY is set; topic extraction uses the API",
        )
    if local.which(os.environ.get("ATHENAEUM_CLAUDE_CLI_BIN") or "claude", executable=True) is None:
        return CheckResult(
            name="key_mode",
            status="warn",
            detail=(
                "setup pending: no ANTHROPIC_API_KEY (process env or cached "
                f"{cache_dir / 'config.env'}) and no `claude` binary on PATH; "
                "compiles cannot run"
            ),
            fix=(
                "install Claude Code (https://claude.com/claude-code), then "
                f"{_LOGIN_FIX} — see {_api_key_section()}"
            ),
        )
    return CheckResult(
        name="key_mode",
        status="warn",
        detail=(
            "setup pending: no ANTHROPIC_API_KEY (process env or cached "
            f"{cache_dir / 'config.env'}) — topic extraction falls back to a "
            "regex extractor until a key or Claude Code login is configured"
        ),
        fix=_api_key_fix(),
    )


# ---------------------------------------------------------------------------
# Check 6: search index built.
# ---------------------------------------------------------------------------


def _fts5_unreadable_reason(cache_dir: Path) -> str | None:
    """``None`` when the fts5 DB opens read-only and answers a trivial query,
    else the reason it does not (a present-but-corrupt index is breakage, not
    pending setup -- issue athenaeum#2906). Read-only: ``mode=ro`` URI."""
    try:
        conn = local.sqlite("wiki_index", cache_dir=cache_dir, read_only=True)
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        return str(exc)
    return None


def check_search_index(
    cache_dir: Path, config: dict[str, object] | None
) -> CheckResult:
    """Whether the configured search backend's index has actually been
    built (issue athenaeum#2298 AC1), reading the SAME ``search_backend``
    config key :func:`athenaeum._cmd_query.cmd_recall` resolves through.
    """
    from athenaeum.recall_settings import resolve_search_backend

    # Issue athenaeum#2458: one resolution rule, `resolve_search_backend`.
    backend = resolve_search_backend(config if isinstance(config, dict) else None)
    fix = (
        "run `athenaeum reindex --path <knowledge-root>` to build it, or "
        "start a Claude Code session (the SessionStart hook builds it "
        f"automatically) — see {docs_url('guides/sidecar.md')}"
    )
    if backend == "fts5":
        from athenaeum.search import fts5_index_available

        if fts5_index_available(cache_dir):
            problem = _fts5_unreadable_reason(cache_dir)
            if problem is not None:
                return CheckResult(
                    name="search_index",
                    status="fail",
                    detail=f"fts5 index at {cache_dir} is unreadable: {problem}",
                    fix=(
                        "delete the index file and rebuild it with "
                        "`athenaeum reindex --path <knowledge-root>`"
                    ),
                )
            return CheckResult(
                name="search_index", status="ok", detail=f"fts5 index present at {cache_dir}"
            )
        return CheckResult(
            name="search_index",
            status="warn",
            detail=f"setup pending: no fts5 index found under {cache_dir}",
            fix=fix,
        )
    if backend == "vector":
        # `_VECTOR_DIR` is search.py's own private constant -- imported
        # directly rather than duplicating the literal (same precedent as
        # tests/test_search.py's own direct imports of it) because search.py
        # exposes no public `vector_index_available` counterpart to
        # `fts5_index_available`.
        from athenaeum.search import _VECTOR_DIR

        vector_dir = cache_dir / _VECTOR_DIR
        vector_info = local.dir_info("wiki_vectors", cache_dir=cache_dir)
        if vector_info.exists and not vector_info.empty:
            return CheckResult(
                name="search_index",
                status="ok",
                detail=f"vector index present at {vector_dir}",
            )
        # `[mcp]`-only install: `session-end` / `recall` fall back to fts5 when
        # chromadb is absent (same `find_spec` probe the librarian uses), so an
        # fts5 index is the index this install actually serves from.
        from athenaeum.search import fts5_index_available

        if importlib.util.find_spec("chromadb") is None and fts5_index_available(cache_dir):
            return CheckResult(
                name="search_index",
                status="ok",
                detail=(
                    f"search_backend=vector but chromadb is not installed; using the "
                    f"fts5 fallback index at {cache_dir} (install the [vector] extra "
                    "for semantic search)"
                ),
            )
        return CheckResult(
            name="search_index",
            status="warn",
            detail=f"setup pending: no vector index found under {vector_dir}",
            fix=fix,
        )
    # "keyword" (or any other value): scan-on-query, nothing to build.
    return CheckResult(
        name="search_index",
        status="ok",
        detail=f"search_backend={backend} scans on query; no index to build",
    )


# ---------------------------------------------------------------------------
# Enabled-feature package checks (issue athenaeum#3872). A feature that is
# switched ON but whose package does not import degrades silently at run time
# (one warning per rebuild; a witness failure logged at most once per UTC day,
# athenaeum#3308), so doctor FAILs instead. A feature that is off is "skip".
# ---------------------------------------------------------------------------

#: Injectable import probe: module name -> whether it can be imported. Tests
#: pass a stub (or monkeypatch :func:`_importable`); no package is uninstalled.
ImportProbe = Callable[[str], bool]

#: Injectable "when did the witness ledger last take a write" lookup (an ISO
#: timestamp, or ``None`` when unknown / never written).
LastWriteFn = Callable[[], "str | None"]


def _importable(name: str) -> bool:
    """Whether *name* can be found by the import system (no import is run)."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _install_fix(extra: str) -> str:
    return f'pip install "athenaeum[{extra}]"'


def _explicit_search_backend(store: StorageFacade) -> str | None:
    """The ``search_backend`` value written in ``athenaeum.yaml`` itself, or
    ``None`` when the key is absent (``load_config`` merges the shipped
    default in, so the merged config cannot tell the two apart)."""
    knowledge_dir = store.directory()
    import yaml

    try:
        data = yaml.safe_load(local.read_config(knowledge_dir) or "")
    except (OSError, local.LocalRefusal, UnicodeDecodeError, yaml.YAMLError):
        return None
    raw = data.get("search_backend") if isinstance(data, dict) else None
    return raw if isinstance(raw, str) and raw else None


def check_search_backend_package(
    configured: str | None, *, importable: ImportProbe | None = None
) -> CheckResult:
    """FAIL when ``search_backend: vector`` is configured but ``chromadb``
    (the ``vector`` extra) does not import.

    *configured* is the value written in ``athenaeum.yaml`` (``None`` when
    unset). Only an EXPLICIT ``vector`` counts: the shipped default is
    ``vector`` too, and a quick-start ``[mcp]``-only install runs on that
    default by design (it serves from the fts5 fallback), so a defaulted
    backend is a "skip", never a failure.
    """
    probe = importable or _importable
    if configured != "vector":
        return CheckResult(
            name="search_backend_package",
            status="skip",
            detail=(
                f"search_backend={configured} needs no extra package"
                if configured
                else "search_backend is not set explicitly; the default degrades to fts5 "
                "when chromadb is absent"
            ),
        )
    if probe("chromadb"):
        return CheckResult(
            name="search_backend_package",
            status="ok",
            detail="search_backend=vector and chromadb imports",
        )
    return CheckResult(
        name="search_backend_package",
        status="fail",
        detail=(
            "search_backend=vector but the `chromadb` package is not installed "
            "(provided by the `vector` extra); recall silently falls back to fts5"
        ),
        fix=_install_fix("vector"),
    )


def _witness_ledger_on(config: dict[str, object] | None, cache_dir: Path) -> bool:
    """Whether the witness ledger is enabled, resolved like the hook does:
    process env, else the cached ``config.env`` (read-only), else the yaml
    ``librarian.witness_ledger_enabled`` key. Default off."""
    from athenaeum.env_flags import ENV_FALSE_VALUES, ENV_TRUE_VALUES

    name = "ATHENAEUM_WITNESS_LEDGER_ENABLED"
    raw = os.environ.get(name)
    if raw is None:
        raw = _read_cached_config_env(cache_dir).get(name)
    if raw is not None:
        value = raw.strip().lower()
        if value in ENV_TRUE_VALUES:
            return True
        if value in ENV_FALSE_VALUES or value == "":
            return False
    librarian = config.get("librarian") if isinstance(config, dict) else None
    if isinstance(librarian, dict):
        return librarian.get("witness_ledger_enabled") is True
    return False


def check_witness_package(
    config: dict[str, object] | None,
    cache_dir: Path,
    *,
    importable: ImportProbe | None = None,
) -> CheckResult:
    """FAIL when the witness ledger is enabled but ``athenaeum_witness``
    (the ``witness`` extra) does not import."""
    probe = importable or _importable
    if not _witness_ledger_on(config, cache_dir):
        return CheckResult(
            name="witness_package", status="skip", detail="witness ledger is off"
        )
    if probe("athenaeum_witness"):
        return CheckResult(
            name="witness_package",
            status="ok",
            detail="witness ledger is on and athenaeum_witness imports",
        )
    return CheckResult(
        name="witness_package",
        status="fail",
        detail=(
            "the witness ledger is enabled but the `athenaeum_witness` package is not "
            "installed (provided by the `witness` extra); every prompt fails to record"
        ),
        fix=_install_fix("witness"),
    )


def check_mcp_packages(
    mcp_result: CheckResult,
    *,
    importable: ImportProbe | None = None,
    plugin: PluginInstall | None = None,
) -> CheckResult:
    """FAIL when the MCP server is registered (the ``mcp`` check is "ok") but
    ``mcp`` or ``fastmcp`` (the ``mcp`` extra) does not import."""
    probe = importable or _importable
    if plugin is not None and plugin.enabled:
        return CheckResult(
            name="mcp_packages",
            status="skip",
            detail="the athenaeum plugin installs these for its own server",
        )
    if mcp_result.status != "ok":
        return CheckResult(
            name="mcp_packages", status="skip", detail="the MCP server is not registered"
        )
    missing = [m for m in ("mcp", "fastmcp") if not probe(m)]
    if not missing:
        return CheckResult(
            name="mcp_packages",
            status="ok",
            detail="the MCP server is registered and mcp and fastmcp import",
        )
    names = " and ".join(f"`{m}`" for m in missing)
    return CheckResult(
        name="mcp_packages",
        status="fail",
        detail=(
            f"the MCP server is registered but {names} "
            f"{'is' if len(missing) == 1 else 'are'} not installed "
            "(provided by the `mcp` extra); `athenaeum serve` cannot start"
        ),
        fix=_install_fix("mcp"),
    )


def _default_last_ledger_write() -> str | None:
    """Timestamp of the newest line in the witness ledger; ``None`` when the
    package does not import, the ledger is empty, or it cannot be read."""
    try:
        from athenaeum import witness_attestation

        if not witness_attestation.witness_available():
            return None
        import athenaeum_witness

        newest: str | None = None
        ledger = athenaeum_witness.open_ledger(witness_attestation.resolve_default_witness_dir())
        for line in ledger.lines():
            newest = str(line.ts)
        return newest
    except Exception:  # noqa: BLE001 - a diagnostic must not crash on a broken ledger
        return None


def check_witness_hook_errors(
    config: dict[str, object] | None,
    cache_dir: Path,
    *,
    last_write: LastWriteFn | None = None,
) -> CheckResult:
    """FAIL when ``witness_hook_errors.jsonl`` holds an import-failure record
    newer than the last successful ledger write.

    The hook logs an import failure at most once per UTC day, so the log looks
    quiet while every prompt fails; the record's presence after the last
    write is the durable evidence. Skipped when the witness ledger is off.
    """
    if not _witness_ledger_on(config, cache_dir):
        return CheckResult(
            name="witness_hook_errors", status="skip", detail="witness ledger is off"
        )
    records = local.ledger("witness_hook_errors", cache_dir=cache_dir).read(tolerant=True)
    stamps = [
        t
        for r in records
        if r.get("import_error") is True and (t := parse_ts_utc(r.get("ts"))) is not None
    ]
    if not stamps:
        return CheckResult(
            name="witness_hook_errors",
            status="ok",
            detail="no witness import failure recorded",
        )
    newest_error = max(stamps)
    written = parse_ts_utc((last_write or _default_last_ledger_write)())
    if written is not None and written >= newest_error:
        return CheckResult(
            name="witness_hook_errors",
            status="ok",
            detail="the last witness import failure predates the last ledger write",
        )
    since = (
        "no ledger write on record"
        if written is None
        else f"last ledger write {written.isoformat()}"
    )
    return CheckResult(
        name="witness_hook_errors",
        status="fail",
        detail=(
            f"witness_hook_errors.jsonl records an `athenaeum_witness` import failure at "
            f"{newest_error.isoformat()}, newer than the last successful ledger write "
            f"({since}); the package is missing in the hook's interpreter "
            "(provided by the `witness` extra)"
        ),
        fix=_install_fix("witness"),
    )


def check_index_rebuild(cache_dir: Path) -> CheckResult:
    """Whether a full index rebuild is owed, and whether it keeps failing
    (issue athenaeum#3320).

    A session end never runs a full rebuild: it records
    :mod:`athenaeum.index_rebuild_marker` and leaves the rebuild to the
    nightly ``athenaeum run`` or ``athenaeum reindex``. This check reads that
    marker. A pending rebuild is a warning, since recall is still serving the
    old index. Once :data:`~athenaeum.index_rebuild_marker.FAILURE_WARN_THRESHOLD`
    attempts in a row have failed (raised, or were killed before finishing),
    the warning says so, so a rebuild that can never finish is not silent.
    Read-only.
    """
    from athenaeum import index_rebuild_marker, index_refresh_owed

    marker = index_rebuild_marker.read_marker(cache_dir)
    if marker is None:
        left = index_refresh_owed.vector_left(cache_dir)
        if left is not None:
            return CheckResult(
                name="index_rebuild",
                status="warn",
                detail=f"the vector index is behind since {left[0]}: {left[1]}",
                fix="run `athenaeum reindex --path <knowledge-root>`, or let the nightly "
                "`athenaeum run` catch it up",
            )
        return CheckResult(
            name="index_rebuild", status="ok", detail="no full index rebuild pending"
        )
    fix = (
        "run `athenaeum reindex --full --path <knowledge-root>` outside a "
        "session (it has no session-end deadline), or let the nightly "
        "`athenaeum run` rebuild it"
    )
    if marker.failing:
        return CheckResult(
            name="index_rebuild",
            status="warn",
            detail=(
                f"full index rebuild has failed {marker.consecutive_failures} "
                f"times in a row: {index_rebuild_marker.describe(marker)}"
            ),
            fix=(
                fix
                + "; check that it can finish (time limit, memory, disk) "
                "before it is retried again"
            ),
        )
    return CheckResult(
        name="index_rebuild",
        status="warn",
        detail=index_rebuild_marker.describe(marker),
        fix=fix,
    )


def check_exact_name_index(cache_dir: Path, config: dict[str, object] | None) -> CheckResult:
    """WARN when the vector index is there but the FTS5 index beside it is missing or
    behind: ``recall`` then does not put a new name or alias first (athenaeum#4418)."""
    from athenaeum.recall_settings import resolve_search_backend
    from athenaeum.search import fts5_behind_vector

    name = "exact_name_index"
    # `search_index` covers an install whose only index is FTS5, or that has none yet.
    vectors = local.dir_info("wiki_vectors", cache_dir=cache_dir)
    if resolve_search_backend(config) != "vector" or not vectors.exists or vectors.empty:
        return CheckResult(name, "ok", "no separate FTS5 index is needed")
    problem = fts5_behind_vector(cache_dir)
    if problem is None:
        return CheckResult(name, "ok", "the FTS5 index is not behind the vector index")
    return CheckResult(
        name,
        "warn",
        f"{problem}; recall may not put exact names and aliases first",
        fix="run `athenaeum reindex --path <knowledge-root>`",
    )


def check_relevance_policy(store: StorageFacade) -> CheckResult:
    """FAIL when the relevance policy file exists and cannot be read (athenaeum#4492)."""
    from athenaeum.relevance_policy_file import load_relevance_policy
    from athenaeum.search import relevance_policy_problem
    from athenaeum.storage import NoCallerError

    name = "relevance_policy"
    try:
        problem = relevance_policy_problem(store)
    except NoCallerError:
        return CheckResult(name, "skip", "no caller is set, so the policy was not read")
    if problem is not None:
        return CheckResult(
            name,
            "fail",
            "relevance-policy.md cannot be read, so it is not being applied and raw intake "
            f"notes are left out of the search index: {problem}",
            fix="fix wiki/_schema/relevance-policy.md, then run "
            "`athenaeum reindex --path <knowledge-root>`",
        )
    if not load_relevance_policy(store).present:
        return CheckResult(name, "skip", "no relevance policy file")
    return CheckResult(name, "ok", "the relevance policy can be read")


# ---------------------------------------------------------------------------
# Check 7: last compile time -- informational only (never fails: a fresh
# install that has never run `athenaeum run` yet is not a broken install).
# ---------------------------------------------------------------------------


def check_vector_health(cache_dir: Path) -> CheckResult:
    """WARN while a vector refresh or query failure stands: recall keeps
    answering, from an index that is behind or from keyword matches only."""
    from athenaeum.hook_status import unresolved_vector_failures

    failures = unresolved_vector_failures(cache_dir)
    if not failures:
        return CheckResult(
            name="vector_health", status="ok", detail="no unresolved vector failure"
        )
    return CheckResult(
        name="vector_health",
        status="warn",
        detail="; ".join(
            (
                f"the build record could not be written at {f.get('ts')} "
                f"({f.get('detail')}); the index itself is current"
                if "indexed_at" in f
                else f"{f.get('event')} at {f.get('ts')} ({f.get('detail')})"
            )
            for f in failures
        ),
        fix="run `athenaeum reindex --path <knowledge-root>`",
    )


def check_last_compile(cache_dir: Path) -> CheckResult:
    """The most recent librarian compile run's timestamp, if any (issue
    athenaeum#2298 AC1). Always ``"ok"`` -- "never compiled yet" is a normal
    state for a fresh install, not a broken link.
    """
    from athenaeum.run_summary_log import (
        default_run_summary_ledger_path,
        read_run_summary_ledger,
    )

    ledger_path = default_run_summary_ledger_path(cache_dir)
    records = read_run_summary_ledger(ledger_path)
    if not records:
        return CheckResult(
            name="last_compile", status="ok", detail="no compile run recorded yet"
        )
    latest_ts = records[-1].get("ts")
    detail = f"last compile: {latest_ts}" if latest_ts else "last compile: (timestamp unavailable)"
    return CheckResult(name="last_compile", status="ok", detail=detail)


def check_ingest_set_aside(cache_dir: Path) -> CheckResult:
    """Raw files ``ingest`` will not compile as things stand (athenaeum#4159),
    counted by reason. Always ``"ok"``: setting one aside is not a broken link.
    """
    from athenaeum.intake_waiting import set_aside_summary

    counts, names_in = set_aside_summary(cache_dir)
    if not counts:
        return CheckResult(name="ingest_set_aside", status="ok", detail="no raw files set aside")
    listed = ", ".join(f"{reason}={n}" for reason, n in counts.items())
    return CheckResult(
        name="ingest_set_aside",
        status="ok",
        detail=f"raw files set aside: {listed}; names in {names_in}",
    )


def _note_shown(raw: Any, config: dict) -> str:
    """The raw note *raw* as a line about it may name it: by its file, or only by its folder
    when the file name holds a value a privacy rule flags, or the name or uid of its page."""
    from athenaeum.models import note_blocks
    from athenaeum.privacy_decide import awake_rules, flagged_spans

    def words(value: object) -> str:
        return "-" + re.sub(r"[\W_]+", "-", str(value).casefold()).strip("-") + "-"

    def silent(text: str) -> bool:
        found = flagged_spans(awake_rules(config), text, None, config)
        return not found.failed and not found.spans

    folder, _, name = str(raw.ref).rpartition("/")
    place = "a note in raw/"
    try:
        if silent(folder):
            place = f"a note in raw/{folder}/" if folder else place
        elif folder:
            return place
        said: list[object] = []
        for block in note_blocks(raw.content)[0]:
            aliases = block.get("aliases")
            said += [block.get("uid"), block.get("name")]
            said += aliases if isinstance(aliases, list) else [aliases]
        stem = words(name.removesuffix(".md"))
        told = any(value and words(value) in stem for value in said)
        return place if told or not silent(name) else str(raw.ref)
    except Exception:  # noqa: BLE001 -- a name that cannot be judged is not shown
        return place


def _first_five(shown: list[str]) -> str:
    more = f" and {len(shown) - 5} more" if len(shown) > 5 else ""
    return ", ".join(sorted(shown)[:5]) + more


#: How many files a row names, unless all are asked for.
_NAMED = 20
_ALL_NAMES: ContextVar[bool] = ContextVar("athenaeum_doctor_all_names", default=False)


@contextmanager
def naming_all(wanted: bool) -> Iterator[None]:
    """``doctor --all-names``: within this context :func:`_named` leaves nothing out."""
    token = _ALL_NAMES.set(wanted)
    try:
        yield
    finally:
        _ALL_NAMES.reset(token)


def _named(names: list[str]) -> str:
    """*names* for a row: the first :data:`_NAMED`, and how to see the rest."""
    if _ALL_NAMES.get() or len(names) <= _NAMED:
        return ", ".join(names)
    more = len(names) - _NAMED
    return f"{', '.join(names[:_NAMED])} and {more} more (`athenaeum doctor --all-names`)"


def _in_quarantine(store: StorageFacade, names: list[str]) -> list[str]:
    """Each of *names* with the id ``athenaeum quarantine release`` takes, where it has one."""
    from athenaeum.quarantine import list_pending_quarantine

    try:
        records = list_pending_quarantine(store)
    except (OSError, ValueError, BackendKeyError):
        records = []
    ids = {f"wiki/{each.get('quarantine_path')}": each.get("id") for each in records}
    return [f"{name} (id {ids[name]})" if name in ids else f"{name} (no id)" for name in names]


#: What makes a file in ``raw/auto-memory/`` count as a memory, for one that was corrected.
MEMORY_ADVICE = (
    "an auto-memory file is compiled only when `metadata:` in it has `type: feedback`, `project`, "
    "`reference`, `user` or `recall`, or its name starts with one of these and `_`; a `type:` "
    "outside `metadata:` alone does not count"
)
#: How a corrected file leaves the quarantine.
QUARANTINE_ADVICE = (
    "a corrected file in wiki/_quarantine/ goes back to raw/ with `athenaeum quarantine release "
    "--id <id> --apply`; one with no id has no record there, so move it by hand to the folder "
    "below raw/ that it is in below wiki/_quarantine/ (a run finds no note in raw/ itself)"
)
#: What to do about a file whose frontmatter is not valid YAML.
UNREADABLE_ADVICE = (
    "correct the frontmatter of the files named as one that cannot be read: a value that has "
    "`: ` in it or starts with a backtick or another mark needs quotes around it, as often "
    "`description:` does, and the block needs a closing `---`. A committed file is named until "
    "the correction is committed too"
)


def _advice_for_private(kinds: Iterable[str]) -> list[str]:
    """What to do about held notes that belong in a private place, by the ends of *kinds*.
    Their entries are not in ``wiki/``, so no advice names the list there."""
    from athenaeum.stuck_ledger import LABEL_NOT_READ, MORE_THAN_ITS_PAGE, TYPE_NOT_READ

    known = {
        "no-private-page": "look for the page of the note in the private store; one whose uid has "
        "other characters than letters, digits, `_` and `-` is not found by itself. If it is "
        "there, add by hand what is new and delete the note. If not, give the note a name, and a "
        "type as wiki/_schema/types.md writes it",
        MORE_THAN_ITS_PAGE: "split the note: one for the private page and one for the rest",
        TYPE_NOT_READ: "say at the start of the note who or what it is about",
        LABEL_NOT_READ: "",  # has a line of its own
    }
    found = {
        next((text for end, text in known.items() if kind.endswith(end)), "other")
        for kind in kinds
    }
    advice = [text for text in known.values() if text and text in found]
    if "other" in found:
        advice.append("the log of the run that tried it last, on this machine, says why")
    return [*advice, "an edited note is tried again"]


def check_private_locations(
    store: StorageFacade, config: dict, wiki_folder: Path, cache_dir: Path | None
) -> CheckResult:
    """A private location that held something and whose folder is missing or empty now
    (athenaeum#4580). Read-only."""
    from athenaeum.contact_records_left import contact_location_signs
    from athenaeum.storage import StorageConfigError, private_locations_away

    try:
        signs = contact_location_signs(store, config, wiki_folder, cache_dir=cache_dir)
        away = private_locations_away(store, config, also=signs)
    except StorageConfigError as exc:
        return CheckResult("private_locations", "skip", f"the settings cannot be used: {exc}")
    if not away:
        return CheckResult("private_locations", "ok", "no private location is missing")
    return CheckResult(
        "private_locations",
        "warn",
        "; ".join(each.found for each in away)
        + ". Nothing is written there, and the notes that need it stay in raw/",
        fix="; ".join(each.fix for each in away),
    )


def check_held_notes(store: StorageFacade, config: dict, wiki_folder: Path) -> CheckResult:
    """WARN about notes that failed too often to be tried again, and about a machine that
    refuses writes: in *wiki_folder* now, or for a note at its last try. Writes nothing."""
    from athenaeum.intake import discover_raw_files, memories_left_out
    from athenaeum.intake_waiting import HELD_STUCK, held_raw_refs
    from athenaeum.librarian import _WRITE_CHECK_BYTES
    from athenaeum.page_labels import PAGE_NOT_WRITTEN, POINTER_REFUSED
    from athenaeum.run_bookkeeping import load_quarantine_candidates
    from athenaeum.run_settings import librarian_stuck_file_threshold
    from athenaeum.storage import (
        StorageConfigError,
        label_rules,
        left_by_older_versions,
        private_pages_in_wiki,
        whole_page_types,
    )
    from athenaeum.stuck_ledger import (
        LABEL_NOT_READ,
        PAGE_STILL_PUBLIC,
        PRIVATE_PAGE_LABELS,
        has_private_list,
        load_stuck_ledger,
        machine_failures,
        notes_waiting,
        stuck_content_hash,
        waits_by_itself,
    )

    parts, fixes = [], []
    # First: a folder that takes no write takes no list of failed notes either.
    closed = local.folder_refuses_write(wiki_folder, _WRITE_CHECK_BYTES)
    if closed is not None:
        parts.append(f"the wiki folder takes no write now ({closed}), so no note is compiled")
    ledger = load_stuck_ledger(store)
    raws = discover_raw_files(store, config, reader=store.content_reader()) if ledger else []
    reasons = held_raw_refs(
        store, raws, stuck_threshold=librarian_stuck_file_threshold(config)
    )
    stuck = [ref for ref, reason in reasons.items() if reason == HELD_STUCK]
    private = [r for r in stuck if ledger[r].get("last_error") in PRIVATE_PAGE_LABELS]
    refused_line = [
        raw.ref
        for raw in raws
        if (entry := ledger.get(raw.ref))
        and entry.get("last_error") == POINTER_REFUSED
        and entry.get("hash") == stuck_content_hash(raw)
    ]
    not_written = [
        raw.ref
        for raw in raws
        if (entry := ledger.get(raw.ref))
        and entry.get("last_error") == PAGE_NOT_WRITTEN
        and entry.get("hash") == stuck_content_hash(raw)
    ]
    held = [ref for ref in stuck if ref not in {*private, *refused_line, *not_written}]
    refused = machine_failures(ledger, raws)
    waiting = [
        raw.ref
        for raw in raws
        if (entry := ledger.get(raw.ref))
        and entry.get("last_error") == "NotPlacedError"
        and entry.get("hash") == stuck_content_hash(raw)
    ]
    by_ref = {raw.ref: raw for raw in raws}
    # athenaeum#3174: the entries of these are kept on this machine and not in wiki/.
    own = [ref for ref in held if ledger[ref].get("private")]
    if held:
        kinds = Counter(str(ledger[ref].get("last_error", "unknown")) for ref in held)
        named = _first_five([_note_shown(by_ref[ref], config) for ref in own])
        listed = ", ".join(f"{kind}={n}" for kind, n in sorted(kinds.items()))
        parts.append(
            f"{len(held)} note(s) held: they failed too many times in a row ({listed}) "
            "and are not tried again until their text changes"
            + (f". For a private place: {named}" if own else "")
        )
        if len(own) < len(held):
            fixes.append(
                "`last_error_detail` in wiki/_stuck_files.json says why; edit a note to "
                "have it tried again"
            )
        if own:
            fixes.extend(_advice_for_private(str(ledger[ref].get("last_error")) for ref in own))
    trying = [
        raw
        for raw in raws
        if (entry := ledger.get(raw.ref))
        and entry.get("private")
        and int(entry.get("failures", 0)) > 0
        and raw.ref not in {*stuck, *refused_line, *not_written, *waiting}
        and entry.get("hash") == stuck_content_hash(raw)
        and not waits_by_itself(str(entry.get("last_error")))
        and not str(entry.get("last_error")).endswith(LABEL_NOT_READ)
    ]
    if trying:

        def tries(raw: Any) -> str:
            count = int(ledger[raw.ref].get("failures", 0))
            times = "once" if count == 1 else f"{count} times"
            return f"{_note_shown(raw, config)} (tried {times})"

        parts.append(
            f"{len(trying)} note(s) for a private place wait and are tried again by themselves: "
            + _first_five([tries(raw) for raw in trying])
        )
    if private:
        parts.append(
            f"{len(private)} note(s) name a page that is in a private store: anything they "
            "say about public pages is written, the part for the private page waits in raw/: "
            + _first_five([_note_shown(by_ref[ref], config) for ref in private])
        )
        fixes.append(
            "compare each with its page in the private store. A run that was stopped can leave a "
            "note whose page has the text already: then delete the note. Otherwise add the part to "
            "the page by hand, unless it was taken out on purpose, then delete the note. An edited "
            "note is tried again and adds its public text again"
        )
    if refused:
        last = refused[0]
        parts.append(
            f"{len(refused)} note(s) not compiled because this machine refused the write "
            f"at {last.get('last_failed')} ({last.get('last_error_detail')}); they are "
            "tried again by themselves"
        )
    if refused_line:  # athenaeum#4490
        set_aside = sum(ref in stuck for ref in refused_line)
        parts.append(
            f"{len(refused_line)} note(s) stay in raw/ because a page would not take the line "
            f"that points to them ({set_aside} set aside after too many tries)"
        )
        fixes.append(
            "make the page named in the log accept the line, or remove the name from the note; "
            "a note set aside is tried again only once it is edited"
        )
    if not_written:  # athenaeum#4490
        set_aside = sum(ref in stuck for ref in not_written)
        parts.append(
            f"{len(not_written)} note(s) stay in raw/ because a page could not be written "
            f"({set_aside} set aside after too many tries)"
        )
        fixes.append(
            "make the page named in the log writable, or free space on its disk; a note "
            "set aside is tried again only once it is edited"
        )
    if waiting:  # athenaeum#4490: never held, so said here or nowhere.
        parts.append(
            f"{len(waiting)} note(s) stay in raw/ because the private location did not take "
            "them; they are tried again by themselves"
        )
        fixes.append(
            "make the private location writable that privacy.labels private_part, or the "
            "setting for the note's type, names"
        )
    memories, unread_memories, broken_memories, picked_unread = memories_left_out(
        wiki_folder.parent, config
    )
    if memories:
        parts.append(
            f"{memories} memory file(s) that a privacy rule picks, or whose type is kept in a "
            "location outside the index, stay in raw/: no page is made of them"
            + (
                f". The frontmatter of {len(picked_unread)} of them cannot be read, and a file "
                "whose label cannot be told is picked by a rule for a label: "
                + _named(picked_unread)
                if picked_unread
                else ""
            )
        )
        fixes.append(
            "nothing, if that is what you want; otherwise change the label or type of those "
            "files, or the rule"
            + ("; correct the frontmatter of those named first" if picked_unread else "")
        )
    if unread_memories:
        parts.append(
            f"{len(unread_memories)} auto-memory file(s) are not compiled, because their "
            f"frontmatter cannot be read: {_named(unread_memories)}"
        )
    if broken_memories:
        parts.append(
            f"the frontmatter of {len(broken_memories)} other auto-memory file(s) cannot be read: "
            + _named(broken_memories)
        )
    try:
        candidates = load_quarantine_candidates(store)
    except OSError:
        candidates = {}  # a folder that cannot be read is told above
    if large := sum(1 for entry in candidates.values() if entry.get("kept_private")):
        parts.append(
            f"{large} note(s) that went over a limit stay in raw/, because their page may "
            "belong in a private place"
        )
        fixes.append("split those notes, or raise the limit named in the run's log")
    pending = {raw.ref for raw in raws}
    unread = sorted(
        ref
        for ref, entry in ledger.items()
        if ref in pending and str(entry.get("last_error")).endswith(LABEL_NOT_READ)
    )
    if unread:
        shown = _first_five([_note_shown(by_ref[ref], config) for ref in unread])
        parts.append(
            f"{len(unread)} note(s) stay in raw/ because their frontmatter cannot be read and a "
            f"privacy rule asks for their label: {shown}"
        )
        fixes.append("give each a frontmatter block that YAML reads, at the start of the note")
    if public := notes_waiting(ledger, raws, PAGE_STILL_PUBLIC):
        parts.append(
            f"{public} note(s) wait because they are about pages in wiki/ whose type is kept in "
            "another location; they are tried again by themselves"
        )
        fixes.append(
            "move those pages (docs/modules/routing.md, Whole pages in a vault) or change the "
            "setting for their type"
        )
    try:
        ruled = bool(label_rules(config) or whole_page_types(config))
    except StorageConfigError:
        ruled = False
    if ruled and not has_private_list(store):
        parts.append(
            "this machine has no list of notes about private pages yet, so `recall` shows notes "
            "that wait to be compiled only to callers who may read every private place"
        )
        fixes.append("let `athenaeum run` finish once on this machine, with this cache folder")
    try:
        pages = private_pages_in_wiki(store, config)
    except (OSError, StorageConfigError, local.LocalRefusal, BackendKeyError):
        pages = []  # told above, or by the row about the settings
    typed = [f"wiki/{page.name}" for page in pages if page.why == "type"]
    unread_pages = [f"wiki/{page.name}" for page in pages if page.why == "unreadable"]
    broken_pages = [f"wiki/{p.name}" for p in pages if p.broken and p.why != "unreadable"]
    wait = "new notes that give a type are committed only once they are compiled, because "
    if typed:
        parts.append(
            f"{wait}{len(typed)} page(s) are of a type that is kept in a private place: "
            + _named(typed)
        )
        fixes.append(
            "move those pages (docs/modules/routing.md, Whole pages in a vault). Until then "
            "cache/undo has the only copy of a compiled note"
        )
    if unread_pages:
        parts.append(
            f"{wait}the frontmatter of {len(unread_pages)} page(s) cannot be read, so each may be "
            "of a type that is kept in a private place: "
            + _named(unread_pages)
        )
    if broken_pages:
        parts.append(
            f"the frontmatter of {len(broken_pages)} page(s) cannot be read, though their type "
            f"is known: {_named(broken_pages)}"
        )
    aside, made, unread_aside = left_by_older_versions(store, config)
    if unread_aside:
        parts.append(
            f"the frontmatter of {len(unread_aside)} file(s) in wiki/_quarantine/ cannot be read: "
            + _named(_in_quarantine(store, unread_aside))
        )
    if unread_pages or broken_pages or unread_memories or broken_memories or unread_aside:
        fixes.append(UNREADABLE_ADVICE)
    if unread_memories:
        fixes.append(MEMORY_ADVICE)
    if unread_aside:
        fixes.append(QUARANTINE_ADVICE)
    if aside or made:
        parts.append(
            f"{len(aside)} file(s) in wiki/_quarantine/ and {len(made)} memory page(s) "
            "(wiki/auto-*.md) are from notes whose type is kept in a private place: "
            + ", ".join([*aside, *made][:5])
            + (" and more" if len(aside) + len(made) > 5 else "")
        )
        fixes.append(
            "an older version put them there: look at each, and move or delete it. "
            "docs/modules/routing.md, After an upgrade, lists where else to look"
        )
    if away := notes_waiting(ledger, raws):
        parts.append(
            f"{away} note(s) wait for a private store that was not there or takes no page; "
            "they are tried again by themselves"
        )
        fixes.append(
            "connect the disk of the private store, or make the location writable. A private "
            "location inside wiki/ or raw/ takes no page: move it out"
        )
    if closed is not None or refused:
        fixes.append("free disk space, or make the folder writable")
    if not parts:
        return CheckResult("held_notes", "ok", "no note is held")
    return CheckResult("held_notes", "warn", "; ".join(parts), fix="; ".join(fixes))


def check_queue_files(store: StorageFacade, config: dict, knowledge_dir: Path) -> CheckResult:
    """Whether the files of the decision queue can be read (athenaeum#4534), and how many notes
    wait because one cannot."""
    from athenaeum import queue_file
    from athenaeum.intake import discover_raw_files
    from athenaeum.stuck_ledger import QUEUE_UNREADABLE, load_stuck_ledger, notes_waiting

    found = queue_file.problems_beside(knowledge_dir / "wiki" / queue_file.QUESTIONS_FILE)
    if not found:
        return CheckResult("queue_files", "ok", "the decision queue can be read")
    try:
        raws = discover_raw_files(store, config, reader=store.content_reader())
        waiting = f"{notes_waiting(load_stuck_ledger(store), raws, QUEUE_UNREADABLE)} note(s)"
    except (OSError, ValueError, local.LocalRefusal):
        waiting = "a number of notes that cannot be told now"
    return CheckResult(
        "queue_files",
        "fail",
        "; ".join(f"wiki/{one}" for one in found)
        + ". Until this is repaired a run asks nothing and applies no answer. Waiting in raw/ "
        f"with a question to ask: {waiting}",
        "; ".join(f"wiki/{one.name}: {one.fix}" for one in found)
        + ". No athenaeum command writes to the queue meanwhile",
    )


def check_unreadable_labels(store: StorageFacade, config: dict) -> CheckResult:
    """WARN about raw notes held because their label cannot be read, naming them. The
    names stay on this machine. Writes nothing (athenaeum#4490)."""
    from athenaeum.intake import discover_raw_files
    from athenaeum.page_labels import labels_of
    from athenaeum.stricter_note import large_note_label

    rule = labels_of(config)
    if rule is None:
        return CheckResult("unreadable_labels", "ok", "no label rule is configured")
    held = []
    for raw in discover_raw_files(store, config, reader=store.content_reader()):
        try:
            found = large_note_label(rule, raw)
        except OSError:
            found = None
        if found is None or (found.label is None and found.written is None):
            held.append(str(raw.path))
    if not held:
        return CheckResult("unreadable_labels", "ok", "every note's label can be read")
    more = f" and {len(held) - 20} more" if len(held) > 20 else ""
    return CheckResult(
        "unreadable_labels",
        "warn",
        f"{len(held)} raw note(s) count as the strictest because their label cannot be "
        f"read: {', '.join(held[:20])}{more}",
        fix="give each a frontmatter block that reads, with the label once",
    )


def check_batch_request_errors(store: StorageFacade, config: dict) -> CheckResult:
    """WARN about files whose batch requests keep failing (athenaeum#4222)."""
    from athenaeum.run_settings import resolve_batch_failure_report_after
    from athenaeum.stuck_ledger import load_stuck_ledger, request_errors_needing_a_person

    ledger = load_stuck_ledger(store)
    after = resolve_batch_failure_report_after(config)
    stalled = request_errors_needing_a_person(ledger, after)
    if not stalled:
        return CheckResult("batch_request_errors", "ok", "no file needs a person")
    types = sorted({str(ledger[ref].get("last_error", "unknown")) for ref in stalled})
    return CheckResult(
        "batch_request_errors",
        "warn",
        f"{len(stalled)} raw file(s) need a person: their batch requests failed "
        f"{after} or more times in a row for a reason that is not the file "
        f"({', '.join(types)}). They are still retried; check the model, the request "
        "settings and the provider",
    )


# ---------------------------------------------------------------------------
# Check 8: schedule state -- scheduled or not (issue athenaeum#2304 AC4).
# ---------------------------------------------------------------------------


def check_run_lock(knowledge_dir: Path, config: dict | None) -> CheckResult:
    """WARN when a live process holds the run lock but its heartbeat is old.

    Such a holder is never broken automatically, so every writing command is refused
    until a person acts. The age is ``librarian.lock_warn_stale_after``.
    """
    from athenaeum.run_settings import resolve_lock_warn_stale_after
    from athenaeum.storage import stale_holder

    stale = stale_holder(knowledge_dir, resolve_lock_warn_stale_after(config))
    if stale is None:
        return CheckResult("run_lock", "ok", "no stuck holder of the run lock")
    return CheckResult("run_lock", "warn", stale.describe(), fix=stale.fix())


def check_schedule_state(
    *,
    home: Path | None = None,
    platform_override: Literal["launchd", "systemd", "cron"] | None = None,
) -> CheckResult:
    """Whether a recurring ``athenaeum run`` schedule is installed, and
    which platform's generator applies (issue athenaeum#2304 AC4).

    ``"ok"`` for both the scheduled and the unscheduled state (an unscheduled
    install is a normal, common state, not a broken one; real-host verification
    that an installed schedule actually FIRES is athenaeum#2366, out of scope
    here). ``"warn"`` when the state is unknown because the crontab cannot be
    read (athenaeum#4200). ``"skip"`` only for a platform with no generator
    (Windows). Delegates entirely to
    :func:`athenaeum.schedule.status`, which is itself read-only.
    ``platform_override`` mirrors that function's own injection, for tests.
    """
    from athenaeum import schedule

    result = schedule.status(home=home, platform_override=platform_override)
    if result.platform is None:
        return CheckResult(name="schedule", status="skip", detail=result.detail)
    if result.scheduled is None:
        return CheckResult(name="schedule", status="warn", detail=result.detail)
    if result.scheduled:
        return CheckResult(name="schedule", status="ok", detail=f"scheduled: {result.detail}")
    return CheckResult(
        name="schedule",
        status="ok",
        detail=f"not scheduled ({result.platform}): {result.detail} -- run "
        "`athenaeum schedule install` to add one",
    )


def check_page_relations(
    store: StorageFacade, text_of: Callable[[str], str | None] | None = None
) -> CheckResult:
    """Count of one-sided parent/child page relation pairs (issue
    athenaeum#2535 AC7) -- a ``parent:`` key with no matching ``related``
    row on the named parent, or the reverse. Counts only, no further
    diagnosis. Read-only (AC5): :func:`athenaeum.page_relations.count_one_sided_relations`
    only ever parses existing frontmatter.

    A missing ``wiki/`` directory reports zero -- there is nothing to
    check, not a broken install (that is :func:`check_last_compile`'s and
    friends' job, not this one's). A page *text_of* gives the text of is not read again.
    """
    wiki_dir = store.directory("wiki")
    from athenaeum.page_relations import count_one_sided_relations

    if not dir_view(wiki_dir).present():
        return CheckResult(name="page_relations", status="ok", detail="0 one-sided pair(s)")
    count = count_one_sided_relations(store, text_of=text_of)
    if count == 0:
        return CheckResult(name="page_relations", status="ok", detail="0 one-sided pair(s)")
    return CheckResult(
        name="page_relations",
        status="fail",
        detail=f"{count} one-sided parent/child pair(s)",
        fix="athenaeum relate --child <uid> --parent <uid> (or --detach) to repair each pair",
    )


def check_name_comparison(store: StorageFacade) -> CheckResult:
    """Files and pages the duplicate-name comparison has not reached (athenaeum#4190)."""
    from athenaeum.stuck_ledger import (
        STUCK_MANIFEST_NAME,
        UNCOMPARED_NAMES_MANIFEST_NAME,
        check_manifest,
        load_stuck_ledger,
        load_uncompared_names,
    )

    # The loaders read a refused or damaged file as an empty list, so look first:
    # a refusal raises here, and a file that is there but no list is reported.
    for name in (STUCK_MANIFEST_NAME, UNCOMPARED_NAMES_MANIFEST_NAME):
        try:
            check_manifest(store, name)
        except ValueError:
            return CheckResult(
                "name_comparison",
                "warn",
                f"wiki/{name} cannot be read as a list, so what is still to be "
                "compared is unknown",
            )
    waiting = sum(1 for entry in load_stuck_ledger(store).values() if entry.get("model_waits"))
    uncompared = len(load_uncompared_names(store))
    if not waiting and not uncompared:
        return CheckResult("name_comparison", "ok", "names are being compared")
    return CheckResult(
        "name_comparison",
        "warn",
        f"names were not compared: the embedding model did not answer. {waiting} "
        f"file(s) waiting for it; {uncompared} page(s) created without the comparison, "
        "to be compared once it answers",
    )


def check_merge_rejected_with_targets(
    store: StorageFacade, text_of: Callable[[str], str | None] | None = None
) -> CheckResult:
    """A ``merge_rejected_with:`` entry naming no live page (issue
    athenaeum#2546 AC4) -- e.g. the page it named was removed by hand
    outside the fold/rename primitives (both of which keep an old identity
    resolvable via ``aliases:``, so a routine rename or fold never trips
    this). Read-only: parses existing frontmatter only, same as
    :func:`check_page_relations`.

    Resolution is identity-extended exactly like
    :func:`athenaeum.declared_relationships.declared_relationship` -- an
    entry matching ANY live page's ``name:`` OR one of its ``aliases:``
    counts as resolved -- via
    :func:`athenaeum.declared_relationships.unresolved_merge_rejected_with`,
    so this reuses the one primitive rather than re-deriving the match. A page *text_of*
    gives the text of is not read again.
    """
    wiki_dir = store.directory("wiki")
    from athenaeum.declared_relationships import (
        DeclaredRelationshipFacts,
        unresolved_merge_rejected_with,
    )
    from athenaeum.models import parse_frontmatter

    wiki_view = dir_view(wiki_dir)
    if not wiki_view.present():
        return CheckResult(
            name="merge_rejected_with_targets", status="ok", detail="0 dangling link(s)"
        )

    facts: list[DeclaredRelationshipFacts] = []
    top_level = sorted(m.key.name for m in wiki_view.pages.list() if "/" not in m.key.name)
    for page_name in top_level:
        try:
            text = None if text_of is None else text_of(page_name)
            if text is None:
                raw = wiki_view.pages.read(page_name)
                if raw is None:
                    continue
                text = raw.decode("utf-8")
            meta, _ = parse_frontmatter(text)
        except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
            continue
        if not isinstance(meta, dict):
            continue
        name = meta.get("name")
        if not isinstance(name, str):
            name = ""
        rejected_raw = meta.get("merge_rejected_with")
        rejected = [str(r) for r in rejected_raw] if isinstance(rejected_raw, list) else []
        aliases_raw = meta.get("aliases")
        aliases = (
            [str(a) for a in aliases_raw if isinstance(a, str)]
            if isinstance(aliases_raw, list)
            else []
        )
        if name or rejected:
            facts.append(
                DeclaredRelationshipFacts(
                    name=name, merge_rejected_with=rejected, aliases=aliases
                )
            )

    dangling = unresolved_merge_rejected_with(facts)
    if not dangling:
        return CheckResult(
            name="merge_rejected_with_targets", status="ok", detail="0 dangling link(s)"
        )
    shown = ", ".join(f"{page!r} -> {entry!r}" for page, entry in dangling[:5])
    if len(dangling) > 5:
        shown += f", ... ({len(dangling) - 5} more)"
    return CheckResult(
        name="merge_rejected_with_targets",
        status="fail",
        detail=f"{len(dangling)} dangling merge_rejected_with link(s): {shown}",
        fix=(
            "the named page no longer exists under wiki/ with that name or "
            "alias -- fix the frontmatter by hand, or revoke the stale link "
            "with `athenaeum decisions revoke-merge-rejection --apply`"
        ),
    )


def _merged_on(meta: Mapping[str, object]) -> str:
    """The day the text of a page was last merged into by a run, ``""`` when it never was."""
    sources = meta.get("field_sources")
    body = str(sources.get("body") or "") if isinstance(sources, Mapping) else ""
    return body.rpartition(":")[2] if body.startswith("claude:tier3-merge:") else ""


def check_folded_page_text(
    store: StorageFacade, text_of: Callable[[str], str | None] | None = None
) -> CheckResult:
    """Folded pages with text that a run added after the fold (athenaeum#4598).

    Up to 0.40.1 a note about a folded page could add its text to that page, which no
    reader is shown. A folded page has no text of its own once the fold put it in the undo
    area, so any text there came later. An older fold left the text in place: there the day
    of the last merge is compared with the day of the fold. When they are the same, or no
    record says when the fold was, it cannot be told.
    """
    from athenaeum.fold_bodies import FOLD_BODY_UNDO_FIELD
    from athenaeum.merge_provenance import NO_MERGE_KINDS, read_merge_provenance
    from athenaeum.models import parse_frontmatter
    from athenaeum.tombstone_sources import is_folded

    name = "folded_page_text"
    wiki_dir = store.directory("wiki")
    wiki_view = dir_view(wiki_dir)
    folded_on: dict[str, str] = {}
    added: list[str] = []
    unknown: list[str] = []
    if wiki_view.present():
        for record in read_merge_provenance(wiki_dir):
            if record.get("applied", True) and record.get("write_kind") not in NO_MERGE_KINDS:
                for source in record.get("folded_sources") or []:
                    folded_on[Path(str(source)).name] = str(record.get("ts") or "")[:10]
    listed = wiki_view.pages.list() if wiki_view.present() else []
    for page in sorted(m.key.name for m in listed if "/" not in m.key.name):
        try:
            text = None if text_of is None else text_of(page)
            if text is None:
                raw = wiki_view.pages.read(page)
                if raw is None:
                    continue
                text = raw.decode("utf-8")
            if "folded" not in text:
                continue
            meta, body = parse_frontmatter(text)
        except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
            continue
        if not is_folded(meta) or not body.strip():
            continue
        merged, folded = _merged_on(meta), folded_on.get(page, "")
        if meta.get(FOLD_BODY_UNDO_FIELD) or (folded and merged > folded):
            added.append(page)
        elif merged and merged >= folded:
            unknown.append(page)
    found = (
        f"{len(added)} folded page(s) with text added after the fold, "
        f"{len(unknown)} where that cannot be told"
    )
    if not added and not unknown:
        return CheckResult(name, "ok", found)
    return CheckResult(
        name,
        "warn",
        f"{found}: {_named(added + unknown)}",
        fix=(
            "no reader is shown a folded page. Move what the page named in `folded_into` "
            "does not say to that page by hand, and take the text off the folded page"
        ),
    )


def check_interval_schedule_state(
    *, home: Path | None = None, loader: LoaderFn | None = None
) -> CheckResult:
    """Whether the periodic ``ingest --if-triggered`` unit is installed and
    loaded (athenaeum#4163). Not installed is normal; installed and not loaded
    is a warning. The platform loader is asked only when a unit is recorded."""
    from athenaeum import schedule_interval

    result = schedule_interval.status(home=home, loader=loader)
    broken = result.detail != "not installed" and not result.loaded
    return CheckResult(
        name="interval_schedule", status="warn" if broken else "ok", detail=result.detail
    )


#: A unit file larger than this is not a unit `doctor` reads.
_UNIT_MAX_BYTES = 256 * 1024

_FLAG_NAME = re.compile(r"--[A-Za-z0-9][A-Za-z0-9-]{0,47}")
_UNIT_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._@+-]")


def _unit_label(name: str) -> str:
    """*name* as it is printed: anything but plain file-name characters becomes ``?``."""
    return _UNIT_NAME_UNSAFE.sub("?", name)[:80]


def _unit_command(kind: str, data: bytes) -> list[str] | None:
    """The command a unit file starts, as an argument list.

    Empty when the unit names no command; ``None`` when the file cannot be read
    as a unit (not a plist, or an ``ExecStart`` whose quotes do not balance).

    launchd accepts a comment with ``--`` in it; the XML parser of ``plistlib``
    does not. A plist that does not parse is read again without its comments.
    """
    import plistlib
    import shlex

    if kind == "service_units_launchd":
        try:
            try:
                loaded = plistlib.loads(data)
            except Exception:  # noqa: BLE001 - see below
                loaded = plistlib.loads(re.sub(rb"<!--.*?-->", b"", data, flags=re.DOTALL))
        except Exception:  # noqa: BLE001 - whatever plistlib raises, the file is not a plist
            return None
        args = loaded.get("ProgramArguments") if isinstance(loaded, dict) else None
        return [a for a in args if isinstance(a, str)] if isinstance(args, list) else []
    for line in data.decode("utf-8", errors="replace").splitlines():
        if line.strip().startswith("ExecStart="):
            try:
                return shlex.split(line.strip()[len("ExecStart=") :].lstrip("-@:+!"))
            except ValueError:
                return None
    return []


def _athenaeum_arguments(command: list[str]) -> list[str] | None:
    """The arguments *command* passes to athenaeum, or ``None`` when it starts something else.

    Only a unit whose own program is the ``athenaeum`` executable, or a Python
    interpreter run as ``-m athenaeum``, is recognised. A unit that reaches
    athenaeum through a shell or a wrapper script is not judged.
    """
    if not command:
        return None
    program = command[0].rpartition("/")[2]
    if program == "athenaeum":
        return command[1:]
    if program.startswith("python") and command[1:3] == ["-m", "athenaeum"]:
        return command[3:]
    return None


def _unaccepted_flags(arguments: list[str], parser: Any) -> list[str]:
    """The flag names in *arguments* that *parser* (the whole command line) does not accept.

    Only a flag's name is ever returned, never a value: the text after ``=`` is
    dropped, and the argument that follows a flag is skipped, because it may be
    that flag's value even when it starts with ``--``. A name that is not
    plainly a flag name is returned as ``(an option)``.
    """
    import argparse

    options: dict[str, Any] = dict(parser._option_string_actions)
    for token in arguments:
        if token.startswith("-"):
            continue
        choices = next(
            (
                action.choices
                for action in parser._actions
                if isinstance(action, argparse._SubParsersAction)
            ),
            None,
        )
        if not choices or token not in choices:
            break
        parser = choices[token]
        options.update(parser._option_string_actions)
    unknown: list[str] = []
    skip = False
    for token in arguments:
        if skip:
            skip = False
            continue
        if token == "--":
            break
        if not token.startswith("--"):
            continue
        flag, has_value, _ = token.partition("=")
        # argparse also takes an unambiguous prefix of a flag; never report one.
        matches = [option for option in options if option.startswith(flag)]
        if matches:
            action = options.get(flag) or options[matches[0]]
            # Its value, when it takes one, is the next argument: never a flag to judge.
            skip = not has_value and getattr(action, "nargs", None) != 0
            continue
        skip = not has_value
        shown = flag if _FLAG_NAME.fullmatch(flag) else "(an option)"
        if shown not in unknown:
            unknown.append(shown)
    return unknown


def check_service_unit_flags(
    *, home: Path | None = None, cli_parser: Callable[[], Any] | None = None
) -> CheckResult:
    """FAIL when a service unit starts athenaeum with a flag the command line no longer takes.

    Such a unit exits as soon as its service manager starts it, and is started
    again, for as long as nobody looks at its log. The units read are the
    launchd agents and systemd user units in the user's own directories whose
    program is athenaeum itself (:func:`_athenaeum_arguments`). Nothing is
    written. A unit that is a symbolic link, is larger than
    :data:`_UNIT_MAX_BYTES` or cannot be parsed is not judged and is listed as
    not read (a warning). Only flag names are printed, never a value, and a
    unit's file name is printed with unusual characters replaced.

    *cli_parser* builds the whole command-line parser. The command line passes
    its own builder; this module sits below it and cannot import it. Without
    one nothing is judged, and the row says so.
    """
    if cli_parser is None:
        return CheckResult(
            name="service_unit_flags",
            status="ok",
            detail="not checked: no command-line parser was given to compare units against",
        )
    parser = cli_parser()
    judged = 0
    problems: list[str] = []
    unread: list[str] = []
    for kind, pattern in (
        ("service_units_launchd", "*.plist"),
        ("service_units_systemd", "*.service"),
    ):
        folder = local.host_dir(kind, home=home)
        directory = folder.probe().resolved
        for name in folder.list(pattern):
            label = _unit_label(name)
            if local.probe(directory / name).is_symlink:
                unread.append(f"{label} (a symbolic link)")
                continue
            try:
                data = folder.file(name).read(_UNIT_MAX_BYTES + 1)
            except (OSError, local.KindError):
                unread.append(f"{label} (unreadable)")
                continue
            if len(data) > _UNIT_MAX_BYTES:
                unread.append(f"{label} (larger than {_UNIT_MAX_BYTES} bytes)")
                continue
            command = _unit_command(kind, data)
            if command is None:
                unread.append(f"{label} (not a readable unit)")
                continue
            arguments = _athenaeum_arguments(command)
            if arguments is None:
                continue
            judged += 1
            unknown = _unaccepted_flags(arguments, parser)
            if unknown:
                problems.append(f"{label} passes {', '.join(unknown)}")
    not_read = f" Not read: {'; '.join(unread)}." if unread else ""
    if problems:
        return CheckResult(
            name="service_unit_flags",
            status="fail",
            detail=(
                "a service unit starts athenaeum with a flag this version does not "
                "accept, so it exits every time it is started: "
                + "; ".join(problems)
                + ". Remove the flag from the unit and reload it; "
                "docs/guides/upgrading.md lists what replaced each removed flag." + not_read
            ),
        )
    return CheckResult(
        name="service_unit_flags",
        status="warn" if unread else "ok",
        detail=f"{judged} unit(s) start athenaeum; none passes a flag it does not accept."
        + not_read,
    )


def _drop_doubts(store: StorageFacade, config: dict, drops: object) -> list[str]:
    """What in ``drops:`` names a folder or a principal that is not there."""
    from collections.abc import Mapping

    from athenaeum import access

    if not isinstance(drops, Mapping):
        drops = {"default": drops}
    doubts = []
    names = store.raw.names()
    folders = {"/".join(n.split("/")[:end]) for n in names for end in range(1, n.count("/") + 1)}
    empty = sorted(f for f in drops if f != "default" and f not in folders)
    if empty:
        doubts.append(
            f"no file is under raw/ in: {', '.join(empty)} (the name must match exactly)"
        )
    named = sorted({str(who) for who in drops.values() if str(who) != "owner"})
    if named:
        registry = access.load_configured_principals(store, config)
        unknown = [
            who
            for who in named
            if not any(access.names_operator(p.grant_id, who) for p in registry.principals)
        ]
        if unknown:
            doubts.append(f"the principals registry lists no {', '.join(unknown)}")
    return doubts


def check_local_drops(
    store: StorageFacade, config: dict, *, scan: bool = True
) -> CheckResult:
    """Whether files that local programs drop under ``raw/`` are taken in (athenaeum#3293)."""
    from athenaeum import access

    name = "local_drops"
    try:
        policy = access.load_policy(config)
    except access.PolicyError as exc:
        return CheckResult(name, "warn", f"the access: policy is invalid ({exc})")
    if policy.is_single_owner:
        return CheckResult(name, "ok", "no access: policy; every dropped file is the owner's")
    drops = policy.data.get("drops")
    try:
        held = store.raw.held(config, read=scan)
        doubts = [] if drops is None else _drop_doubts(store, config, drops)
    except Exception as exc:  # noqa: BLE001 - a store that cannot be opened is a row, not a crash
        return CheckResult(name, "warn", f"held files were not counted ({type(exc).__name__})")
    if doubts:
        said = f"{len(held)} dropped file(s) held; in access: drops:, "
        return CheckResult(name, "warn", said + "; ".join(doubts))
    if not held and drops is not None:
        return CheckResult(name, "ok", "access: drops: covers every dropped file")
    shown = ", ".join(held[:5]) + (f" and {len(held) - 5} more" if len(held) > 5 else "")
    return CheckResult(
        name,
        "warn",
        f"{len(held)} dropped file(s) held, and every new one nobody is named for will be"
        + (f": {shown}" if held else "")
        + ". Say whose they are with access: drops: (for yourself, `drops: owner`)",
    )


def check_access_operator(store: StorageFacade, config: dict) -> CheckResult:
    """Say who the ``access:`` policy's operator is, and whether a remote sign-in is the owner.

    The policy's ``operator:`` may be written ``me`` or ``person:me``; both name
    the registry principal ``me``. A caller the principals registry links to
    that principal is the install's owner over HTTP too, and holds whatever
    ``owner`` is granted. This row states that plainly, so nobody finds it out
    from a grant taking effect.
    """
    from athenaeum import access

    name = "access_operator"
    try:
        policy = access.load_policy(config)
    except access.PolicyError as exc:
        return CheckResult(name, "warn", f"the access: policy is invalid ({exc})")
    if policy.is_single_owner:
        return CheckResult(name, "ok", "no access: policy; the owner is the local account")
    if not policy.operator:
        return CheckResult(
            name,
            "ok",
            "the policy names no operator: the owner is the local account only, and no "
            "remote sign-in is the owner",
        )
    try:
        registry = access.load_configured_principals(store, config)
    except access.PrincipalsError as exc:
        return CheckResult(name, "warn", f"the principals registry is invalid ({exc})")
    found = next(
        (p for p in registry.principals if access.names_operator(p.grant_id, policy.operator)),
        None,
    )
    if found is None:
        return CheckResult(
            name,
            "warn",
            f"operator: {policy.operator} names no person or service in the principals "
            "registry, so no remote sign-in is the owner",
        )
    links = len(registry.identity_keys(found.id))
    return CheckResult(
        name,
        "ok",
        f"operator: {policy.operator} is the registry {found.kind} {found.grant_id}, with "
        f"{links} linked identity key(s). A caller signed in as one of them is the owner "
        "over HTTP and holds what `owner` is granted there",
    )


# ---------------------------------------------------------------------------
# Orchestration + rendering.
# ---------------------------------------------------------------------------


def check_removed_config_keys(config: dict) -> CheckResult:
    """Report removed and unknown keys in ``athenaeum.yaml``.

    FAIL when a removed key that makes a stage refuse or skip is still set
    (``librarian.corrections.sensitive_fields``, ``storage.excluded_*``,
    ``serve.excluded_fields``): the operator must hear it here, not from the
    first scheduled run (athenaeum#3460). WARN for removed keys that are only
    ignored (issue athenaeum#2686: the operator may believe a switch still does
    something) and for unknown top-level sections (a typo'd section reads as
    "this setting does nothing"). Same source of truth as the ``load_config``
    log warning, the ``athenaeum run`` stderr notice and
    ``python -m athenaeum.deploy_check --config-check``:
    :func:`athenaeum.config_core.find_removed_config_keys` and friends.
    """
    from athenaeum.config_core import (
        find_refusing_removed_config_keys,
        find_removed_config_keys,
        find_removed_env_vars,
        find_unknown_config_keys,
        format_removed_env_notice,
        format_removed_key_notice,
    )

    found = find_removed_config_keys(config)
    unknown = find_unknown_config_keys(config)
    removed_env = find_removed_env_vars()
    if not found and not unknown and not removed_env:
        return CheckResult("removed_config_keys", "ok", "no removed or unknown config keys set")
    refusing = dict(find_refusing_removed_config_keys(config))
    parts: list[str] = []
    for key, reason in found:
        notice = format_removed_key_notice(key, reason)
        if key in refusing:
            notice += f" While set, {refusing[key]}."
        parts.append(notice)
    for name, reason in removed_env:
        parts.append(format_removed_env_notice(name, reason))
    if unknown:
        parts.append(
            "unknown top-level config key(s) "
            + ", ".join(f"`{k}`" for k in unknown)
            + ": no section by that name is read, so these settings do nothing "
            "(typo?)"
        )
    detail = " | ".join(parts)
    status: Status = "fail" if refusing else "warn"
    fixes: list[str] = []
    if found:
        fixes.append("delete the listed key(s) from athenaeum.yaml")
    if removed_env:
        fixes.append("unset the listed environment variable(s)")
    if "librarian.corrections.sensitive_fields" in refusing:
        fixes.append(
            "`athenaeum corrections-trust-dryrun` prints the replacement "
            "`storage.routes` block for sensitive_fields"
        )
    if unknown:
        fixes.append("fix or delete the unknown key(s)")
    return CheckResult("removed_config_keys", status, detail, fix="; ".join(fixes))


def check_page_dedup() -> CheckResult:
    """Report that page de-duplication runs (athenaeum#3367).

    There is no switch: every librarian run compares near-duplicate wiki pages
    and queues merge proposals. The run-level call limit, the run deadline and
    the spend ceilings (see the ``spend_limits`` check) bound its cost.
    """
    return CheckResult(
        "page_dedup",
        "ok",
        "page de-duplication runs on every librarian run (always on; bounded by "
        "the run-level call limit, run deadline and spend limits)",
    )


def check_spend_limits(config: dict) -> CheckResult:
    """Report the API dollar limits in force and whether each is a default (athenaeum#3372).

    "ok" for a default or a deliberate limit. The detail names both limits,
    marks a default as such, and says when the per-day default was skipped
    because the spend ledger is off (a notice, status "ok"). A per-day limit the
    operator SET while the ledger is off is "fail": ``load_config`` refuses it
    (athenaeum#3373). A value that is present but not a usable
    limit (a typo such as ``1O``) is a warning naming the key and the value,
    because it reads as "no limit" (athenaeum#3407).
    """
    from athenaeum.provider import global_provider_is_metered
    from athenaeum.spend_settings import (
        format_spend_limit,
        invalid_spend_usd_limit_values,
        spend_per_day_ledger_message,
        spend_per_day_limits_without_ledger,
        spend_usd_per_day_limit,
        spend_usd_per_run_limit,
    )

    metered = global_provider_is_metered(config)
    detail = " | ".join(
        (
            format_spend_limit("per-run", spend_usd_per_run_limit(config), metered=metered),
            format_spend_limit("per-day", spend_usd_per_day_limit(config), metered=metered),
        )
    )
    conflicts = spend_per_day_limits_without_ledger(config)
    if conflicts:
        # ``load_config`` refuses this configuration (athenaeum#3373); doctor
        # loads without the refusal so it can say so.
        return CheckResult(
            "spend_limits",
            "fail",
            f"{spend_per_day_ledger_message(conflicts)} | {detail}",
            fix="set spend.ledger_enabled to true, or remove the per-day limit",
        )
    bad = invalid_spend_usd_limit_values(config)
    if not bad:
        return CheckResult("spend_limits", "ok", detail)
    problems = "; ".join(
        f"spend.{key} is {value!r}, which is not a positive number, null or none, "
        "so it sets no limit"
        for key, value in bad
    )
    return CheckResult(
        "spend_limits",
        "warn",
        f"{problems} | {detail}",
        fix="set the key to a positive number of dollars, or to null for no limit",
    )


def check_trust_policy(config: dict) -> CheckResult:
    """Report the selected trust policy, and FAIL when it cannot be loaded (athenaeum#4176).

    Loading a named policy imports its package and calls its factory once; no
    question is put to it and nothing is written.
    """
    from athenaeum.trust_policy import (
        ASKED_QUESTIONS,
        POLICY_METHODS,
        TrustPolicyLoadError,
        load_trust_policy,
    )

    try:
        loaded = load_trust_policy(config)
    except TrustPolicyLoadError as exc:
        return CheckResult("trust_policy", "fail", str(exc), fix=exc.fix)
    if loaded is None:
        return CheckResult("trust_policy", "ok", "builtin: athenaeum's own rules")
    implements = ", ".join(name for name in POLICY_METHODS if name in loaded.methods)
    return CheckResult(
        "trust_policy",
        "ok",
        f"{loaded.name}, mode {loaded.mode}, interface version {loaded.interface_version}; "
        f"implements {implements}; "
        f"questions this version asks: {', '.join(ASKED_QUESTIONS) or 'none'}",
    )


def check_sensitivity_routing(config: dict) -> list[CheckResult]:
    """A FAIL row when a sensitivity routing setting cannot be read; no row otherwise.

    Intake refuses such a setting, so a report without it would read as healthy
    (athenaeum#3998).
    """
    from athenaeum.storage_settings import (
        SensitivityRoutingConfigError,
        resolve_sensitivity_routing,
    )

    try:
        resolve_sensitivity_routing(config)
    except SensitivityRoutingConfigError as exc:
        return [
            CheckResult(
                "sensitivity_routing",
                "fail",
                str(exc),
                fix="correct the setting in athenaeum.yaml, then run `athenaeum doctor` again",
            )
        ]
    return []


def check_sleeping_privacy_rules(config: dict) -> list[CheckResult]:
    """One INFO-level row naming the privacy rules that do not act, and why (athenaeum#3999)."""
    from athenaeum import privacy_rules
    from athenaeum.storage import StorageConfigError

    try:
        rules = privacy_rules.active_rules(config)
    except StorageConfigError:
        return []  # the store does not open on it, which says more
    asleep = privacy_rules.sleeping_detectors(config)
    lines = [
        f"'{rule.name}' does not act on {detector}: sensitivity class "
        f"'{asleep[detector]}' routes those values by pattern"
        for rule in rules
        for detector in rule.detectors
        if detector in asleep
    ]
    return [CheckResult("privacy_rules", "ok", "; ".join(lines))] if lines else []


def check_privacy_holds(cache_dir: Path | str | None) -> list[CheckResult]:
    """One WARN row when page writes were held in the last week (athenaeum#4002)."""
    from datetime import datetime, timedelta, timezone

    from athenaeum.privacy_settle import grouped_holds
    from athenaeum.storage import hold_rows

    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    recent = [r for r in hold_rows(cache_dir) if str(r.get("at") or "") >= since]
    if not recent:
        return []
    pages = {g["page"] for g in grouped_holds(recent)}
    return [
        CheckResult(
            "privacy_holds",
            "warn",
            f"{len(pages)} page(s) were not written in the last 7 days, because nobody has "
            "decided about a value on them",
            fix="run 'athenaeum privacy holds' to see which",
        )
    ]


def check_allowlist(store: StorageFacade) -> CheckResult:
    """Whether every entry of ``wiki/_pii-allowlist.yml`` can be used."""
    from athenaeum.storage import ClearsUnreadable, unusable_allowlist_lines

    try:
        lines = unusable_allowlist_lines(store)
    except ClearsUnreadable as exc:
        return CheckResult(
            "allowlist",
            "warn",
            f"{exc}: nothing on it counts, so flagged values are withheld",
            fix="give the account that runs athenaeum the right to read the file",
        )
    if not lines:
        return CheckResult("allowlist", "ok", "every entry can be used")
    listed = ", ".join(map(str, lines))
    return CheckResult(
        "allowlist",
        "warn",
        f"{len(lines)} entry(ies) of wiki/_pii-allowlist.yml clear nothing: line {listed}",
        fix="each entry is '- value:' or '- pattern:', with a 'reason:'",
    )


def check_privacy_questions(config: dict, store: StorageFacade) -> CheckResult:
    """Whether every withheld value that waits for the owner has a question (athenaeum#4000)."""
    from athenaeum.privacy_questions import short_names, unasked_count
    from athenaeum.storage import READ_ERRORS, AccessDenied, read_clears

    try:
        count, unread = unasked_count(store, config)
        shortened = len(short_names(store, config))
        unsealed = read_clears(store).unsealed
    except AccessDenied:
        raise
    except READ_ERRORS as exc:
        why = f"the private records could not be read ({type(exc).__name__})"
        return CheckResult("privacy_questions", "warn", why)
    return CheckResult(
        "privacy_questions",
        "warn" if count or unsealed else "ok",
        f"{count} value(s) kept off a page wait for you without an open question"
        + (f"; {unread} with an answer in the queue file no run has read yet" if unread else "")
        + (f"; {shortened} page(s) got a shortened name" if shortened else "")
        + (" (athenaeum privacy holds)" if shortened else "")
        + (
            f"; {unsealed} row(s) of wiki/_privacy_clears.jsonl have no right seal, so what they "
            "say does not count"
            if unsealed
            else ""
        ),
        fix="; ".join(
            [*(["the next 'athenaeum run' asks about them"] if count else ())]
            + [
                *(
                    [
                        "see 'Who is trusted with what' in docs/guides/privacy-rules.md: another "
                        "program or an unreleased version wrote the rows, or this computer does "
                        "not have the store's key"
                    ]
                    if unsealed
                    else ()
                )
            ]
        ),
    )


def check_class_route_deprecation(config: dict) -> list[CheckResult]:
    """One WARN row when a sensitivity class routes values on a pattern match alone.

    No row otherwise (athenaeum#3998).
    """
    from athenaeum import privacy_rules
    from athenaeum.storage import (
        StorageConfigError,
        compile_placement,
        route_for_sensitivity_class,
    )

    try:
        table = compile_placement(config)
    except StorageConfigError:
        return []  # the storage checks report it
    notices = privacy_rules.deprecation_notices(
        config,
        lambda name: table.placement_for(value_class=name),
        lambda name: route_for_sensitivity_class(name, config) is not None,
    )
    if not notices:
        return []
    return [
        CheckResult(
            "class_value_routing",
            "warn",
            # Line breaks kept: the printed rule is YAML to paste.
            "\n".join(notices),
            fix="keep the class route until rules act on matches; the rule to use then is shown",
        )
    ]


def check_unlooked_contact_values(config: dict) -> list[CheckResult]:
    """One WARN row when no privacy rule or class looks for email or phone (athenaeum#4003).

    Such a value stays on a compiled page; before, the compile took it out.
    """
    from athenaeum import privacy_rules

    try:
        rules = privacy_rules.active_rules(config)
    except ValueError:
        return []  # the settings checks report it
    looked = {name for rule in rules for name in rule.detectors}
    looked |= set(privacy_rules.sleeping_detectors(config))
    off = [name for name in ("email", "phone") if name not in looked]
    if not off:
        return []
    return [
        CheckResult(
            "unlooked_contact_values",
            "warn",
            f"no privacy rule looks for: {', '.join(off)}. A compile leaves such values "
            "on the page.",
            fix="add the detector to a rule; `athenaeum privacy scrub` cleans pages",
        )
    ]


def check_placement_conflicts(config: dict) -> CheckResult:
    """FAIL when two settings place the same information in different locations.

    Every reader refuses such a config at load (athenaeum#3526), so a doctor that
    reported the storage checks as skipped and exited 0 would hide it. Names both
    settings and both locations; nothing is moved. Any other invalid storage
    setting is reported by the checks that read it, not here.
    """
    from athenaeum.storage import PlacementConflictError, StorageConfigError, compile_placement

    try:
        compile_placement(config)
    except PlacementConflictError as exc:
        return CheckResult(
            "placement_conflicts",
            "fail",
            str(exc),
            fix="remove one of the two settings, or point both at the same location",
        )
    except StorageConfigError as exc:
        return CheckResult("placement_conflicts", "skip", f"storage config invalid: {exc}")
    return CheckResult("placement_conflicts", "ok", "no two settings place one thing apart")


def check_unmarked_vault_locations(config: dict) -> CheckResult:
    """WARN for each outside-the-corpus location that holds routed fields but is unmarked.

    A custom location that ``storage.mapping`` routes a page type to, that has
    no corpus capability, and that does not carry ``sensitive: true`` keeps
    today's read behaviour (its values are still withheld unless the read flag
    is set), but nothing a report or an access check can read says it is a
    vault (athenaeum#3161). Never "fail": nothing is broken.
    """
    from athenaeum.storage import StorageConfigError, available_adapters, routed_storage_mapping

    try:
        adapters = available_adapters(config)
        mapping = routed_storage_mapping(config)
    except StorageConfigError as exc:
        return CheckResult("unmarked_vault_locations", "skip", f"storage config invalid: {exc}")
    unmarked = sorted(
        {
            name
            for name in mapping.values()
            if name in adapters
            and not adapters[name].corpus_policy.in_corpus
            and not adapters[name].sensitive
        }
    )
    if not unmarked:
        return CheckResult(
            "unmarked_vault_locations", "ok", "no unmarked off-corpus location holds routed fields"
        )
    return CheckResult(
        "unmarked_vault_locations",
        "warn",
        "off-corpus location(s) holding routed fields are not marked sensitive: "
        + ", ".join(unmarked),
        fix="set sensitive: true on each listed storage.adapters entry in athenaeum.yaml",
    )


def check_pages_kept_elsewhere(config: dict, wiki: Path) -> CheckResult:
    """WARN about public pages that a setting keeps in another location.

    A route places new pages only, and a privacy rule moves none by itself. From the counts
    ``athenaeum run`` keeps (:func:`athenaeum.storage_move.pages_kept_elsewhere`): reads no page.
    """
    from athenaeum.config_core import UnusableConfig
    from athenaeum.status import figure_age, kept_pages_elsewhere
    from athenaeum.storage import StorageConfigError
    from athenaeum.storage_move import settings_of_kept_pages

    name = "pages_kept_elsewhere"
    if isinstance(config, UnusableConfig):  # the defaults say nothing about private pages
        return CheckResult(
            name, "skip", "the settings cannot be used, so nothing is known about such pages"
        )
    try:
        settings = settings_of_kept_pages(config)
    except StorageConfigError as exc:
        return CheckResult(name, "skip", f"storage config invalid: {exc}")
    if not settings:
        return CheckResult(name, "ok", "no page type is kept in another location")
    kept = kept_pages_elsewhere(wiki, settings)
    if kept is None:
        return CheckResult(
            name, "skip", "not measured with these settings yet; run `athenaeum status --scan`"
        )
    rows, otherwise, unread, at = kept
    when = f"as of {at} ({figure_age(at)})"
    found = [f"{count} {what} (kept in {to!r})" for what, to, count in rows]
    found += [
        f"perhaps {count} of type {kind!r}, written in another way (kept in {to!r})"
        for kind, to, count in otherwise
    ]
    if unread:
        found.append(f"perhaps {unread} whose frontmatter cannot be read")
    if not found:
        return CheckResult(name, "ok", f"no such page is in a public store, {when}")
    return CheckResult(
        name,
        "warn",
        f"public pages that a setting keeps in another location: {', '.join(found)}, {when}",
        fix="they are not moved by themselves; see "
        f"{docs_url('modules/routing.md#whole-pages-in-a-vault')}"
        + (
            ". For those written in another way, correct the `type:` line first: "
            "`athenaeum storage move-private` names them"
            if otherwise
            else ""
        ),
    )


def check_memory_pages_of_picked_files(
    store: StorageFacade, config: dict
) -> CheckResult:
    """WARN about memory pages with text of a file a page rule picks, such as those compiled
    before the rule, and about those of which that cannot be told (athenaeum#4524)."""
    from athenaeum.config_core import UnusableConfig
    from athenaeum.memory_passes import memory_pages_with_picked_files
    from athenaeum.privacy_rules import page_rules
    from athenaeum.storage import StorageConfigError

    name = "memory_pages_of_picked_files"
    if isinstance(config, UnusableConfig):  # the defaults have no rules
        return CheckResult(
            name, "skip", "the settings cannot be used, so nothing is known about such pages"
        )
    try:
        page_rules(config)
        found = memory_pages_with_picked_files(store, config)
    except StorageConfigError as exc:
        return CheckResult(name, "skip", f"storage config invalid: {exc}")
    except (OSError, local.LocalRefusal, BackendKeyError) as exc:
        return CheckResult(name, "skip", f"could not be measured: {type(exc).__name__}")
    parts = []
    if found.listed:
        parts.append(
            f"{len(found.listed)} memory page(s) have a file that a privacy rule picks among "
            f"their sources: {_named(found.listed)}"
        )
    if found.unknown:
        parts.append(
            f"{len(found.unknown)} memory page(s) have a source that is gone or was changed, so "
            f"it cannot be told whether a rule picks it: {_named(found.unknown)}"
        )
    if not parts:
        return CheckResult(name, "ok", "no memory page has a file that a page rule picks")
    return CheckResult(
        name,
        "warn",
        "; ".join(parts),
        fix="they are not moved or deleted by themselves; see "
        f"{docs_url('guides/privacy-rules.md#memory-files')}",
    )


def check_drop_rows(store: StorageFacade, config: dict) -> CheckResult:
    """WARN about rows of the drop ledger that name or quote a note a rule keeps, or may keep,
    in a private place. Counts only."""
    from athenaeum.config_core import UnusableConfig
    from athenaeum.drops import count_open_rows
    from athenaeum.storage import StorageConfigError

    name = "drop_ledger_private_notes"
    if isinstance(config, UnusableConfig):
        return CheckResult(name, "skip", "the settings cannot be used, so the rules are not known")
    try:
        found = count_open_rows(store)
    except (OSError, BackendKeyError, local.LocalRefusal, StorageConfigError) as exc:
        return CheckResult(
            name, "skip", f"wiki/_drops.jsonl cannot be read ({type(exc).__name__})"
        )
    if not found:
        return CheckResult(name, "ok", "no row of wiki/_drops.jsonl quotes such a note")
    return CheckResult(
        name,
        "warn",
        f"{found} row(s) of wiki/_drops.jsonl name or quote a note that belongs, or may belong, "
        "in a private place",
        fix="read wiki/_drops.jsonl and delete the lines you do not want in the wiki. New rows "
        "leave such notes out. Earlier commits keep the old lines, and so does every copy they "
        "were pushed to",
    )


def check_undeclared_vault_data(
    config: dict,
    store: StorageFacade,
) -> CheckResult:
    """FAIL when the installation holds vault data no rule declares (athenaeum#3170).

    Both halves: a ``storage.mapping`` entry to a location outside the corpus
    that no rule names, and any field held in such a location that no rule
    covers (names and record counts only, never a value). The first is a "fail"
    because every writing command refuses to start until it is declared; the
    second alone is a "warn", and its fix either names the command that prints a
    covering entry or says why there is none (athenaeum#4481). An installation
    with no location outside the corpus in use is "ok".
    """
    from athenaeum.storage import SUGGEST_ROUTES_COMMAND, StorageConfigError
    from athenaeum.vault_declaration import undeclared_report

    unread: list[str] = []
    try:
        report = undeclared_report(config, store, unread=unread)
    except StorageConfigError as exc:
        return CheckResult("undeclared_vault_data", "skip", f"storage config invalid: {exc}")
    missed = (
        f"{len(unread)} record(s) or folder(s) outside the corpus could not be read, so their "
        f"fields were not checked, in: {_counted(unread)}"
    )
    read_fix = "let this user read them, or repair their frontmatter, then run doctor again"
    if not report["undeclared"]:
        if unread:
            return CheckResult("undeclared_vault_data", "warn", missed, fix=read_fix)
        return CheckResult(
            "undeclared_vault_data", "ok", "every field held outside the corpus is declared"
        )
    parts = [
        f"storage.mapping.{m['surface_class']} -> {m['location']} has no rule"
        for m in report["mappings"]
    ]
    parts += [
        f"{u['location']}: field {u['field']} on {u['records']} record(s) has no rule"
        for u in report["uncovered_fields"]
    ]
    status: Status = "fail" if report["mappings"] else "warn"
    fixes: list[str] = []
    if report["suggested_routes"] or report["covering_routes"] or report["mappings"]:
        fixes.append(f"run `{SUGGEST_ROUTES_COMMAND}` and add the printed storage.routes entries")
    fixes += [
        f"no entry is printed for {n['location']}: field {n['field']}: {n['reason']}"
        for n in report["no_route"]
    ]
    if unread:
        fixes.append(read_fix)
    return CheckResult(
        "undeclared_vault_data",
        status,
        "undeclared vault data: " + "; ".join(parts + ([missed] if unread else [])),
        fix="; ".join(fixes),
    )


def check_contact_record_owner(config: dict, store: StorageFacade) -> CheckResult:
    """WARN when a contact record carries the ``uid`` of another person (athenaeum#4545).

    Names pages, never an address. Read-only.
    """
    from athenaeum.contact_record_check import check_contact_record_owners
    from athenaeum.storage import StorageConfigError

    name = "contact_record_owner"
    try:
        found = check_contact_record_owners(store, config)
    except StorageConfigError as exc:
        return CheckResult(name, "skip", f"storage config invalid: {exc}")
    except AccessDenied:
        raise  # run_checks reports a refusal
    except (OSError, ValueError, BackendKeyError, local.LocalRefusal) as exc:
        return CheckResult(name, "skip", f"the pages could not be read ({type(exc).__name__})")
    counted = f"{found.records} contact record(s) checked"
    if found.other_name:
        counted += (
            f"; {found.other_name} have a name that is on no page, as after a page was renamed"
        )
    if found.unread:
        counted += f"; {found.unread} could not be read"
    if not found.taken_over:
        return CheckResult(name, "ok", f"no contact record has another person's uid; {counted}")
    named = [f"{first}: now under {now}" for first, now in found.taken_over[:20]]
    if (more := len(found.taken_over) - len(named)) > 0:
        named.append(f"and {more} more")
    pairs = "; ".join(named)
    return CheckResult(
        name,
        "warn",
        f"{len(found.taken_over)} person(s) may have lost their contact record to somebody "
        f"else: {pairs}; {counted}",
        fix="see 'A contact record under the wrong person' in docs/guides/troubleshooting.md",
    )


def check_do_not_email_marks(config: dict, store: StorageFacade) -> CheckResult:
    """WARN when versions up to 0.39.1 did not see a do-not-email mark (athenaeum#4550) or lost
    one when contact records were folded (athenaeum#4556). Read-only."""
    from athenaeum.contact_record_check import check_marks
    from athenaeum.storage import StorageConfigError

    def told(people: list[str]) -> str:
        more = f"; and {len(people) - 20} more" if len(people) > 20 else ""
        return f"{'; '.join(people[:20])}{more}"

    name = "do_not_email_marks"
    try:
        found = check_marks(store, config)
    except StorageConfigError as exc:
        return CheckResult(name, "skip", f"storage config invalid: {exc}")
    except (OSError, ValueError) as exc:
        return CheckResult(name, "warn", f"the records could not be read ({type(exc).__name__})")
    unseen, lost = found.not_seen, found.lost
    said, fixes = [], []
    if unseen:
        said.append(
            f"{len(unseen)} person(s) are not to be mailed, by a contact record versions up to "
            f"0.39.1 did not look at, or one that cannot be read: {told(unseen)}"
        )
        fixes.append(
            "check whether they were mailed; the next `athenaeum run` puts a mark on the page, "
            "and a record that cannot be read has to be repaired"
        )
    if lost:
        said.append(
            f"{len(lost)} person(s) have no do-not-email mark now, and a contact record that had "
            f"one was folded into theirs: {told(lost)}"
        )
        fixes.append(
            "if the mark still holds, write `do_not_email: true` on their page; the record that "
            "had it is beside theirs, with `.retired` at the end of its name"
        )
    if found.unjudged:
        said.append(
            f"{found.unjudged} retired contact record(s) could not be judged: they do not say "
            "whether they were marked, or into whose record they were folded"
        )
        fixes.append(
            "open the files whose names end with `.retired` beside the contact records, and see "
            "whether one of these has a `do_not_email` mark"
        )
    if found.unread:
        said.append(f"{found.unread} contact record(s) cannot be read, so their marks are unknown")
        fixes.append("repair the contact records that cannot be opened or are not text")
    if not said:
        return CheckResult(name, "ok", "no do-not-email mark was overlooked or lost in a fold")
    return CheckResult(name, "warn", ". ".join(said), fix=". ".join(fixes))


#: advice the rows that read history share: a branch can be there with no commit
_UNBORN_ADVICE = (
    "; where the current branch has no commit but others do, restore it or commit on it"
)


def _parent_git_advice(parent: str, folder: str) -> str:
    """What to do about a parent's ``.git`` that git did not read, harmless step first."""
    return (
        f"check that git is installed and that `git -C {shlex.quote(parent)} status` works "
        "for this user; if that .git is not a repository you use, remove or rename it, or "
        f"give {folder} a repository of its own (`git init` there)"
    )


def _unusable_repository(root: Path) -> str:
    """Why the ``.git`` at *root* gives no history (athenaeum#4508); ``""`` when it does."""
    from athenaeum.storage import HistoryError, is_within_path, repository

    broken = "git could not read the current branch of the repository at the knowledge root"
    try:
        repo = repository(root)
        if repo is None or not is_within_path(repo.root, root):
            return broken
        repo.committed_files()  # HEAD and what it holds
        repo.tracked_paths()  # the index
    except (local.LocalRefusal, BackendKeyError):
        raise
    except AccessDenied:
        return "this caller may not read the repository, so it was not checked"
    except (HistoryError, OSError) as exc:
        if isinstance(exc, PermissionError) and not exc.errno:
            raise
        return broken
    return ""


@offline_git()
def check_storage_history(
    config: dict,
    store: StorageFacade,
) -> CheckResult:
    """Report the declared ``storage.history`` and whether a repository backs it (athenaeum#3160).

    ``none``: an operator's choice of plain files, reported as OK with what is
    lost. ``git`` with no repository: WARN, because destructive operations
    will be refused there (the restore point they rely on is missing). Read-only.
    """
    knowledge_dir = store.directory()
    from athenaeum.config_core import StorageConfigError
    from athenaeum.storage_settings import resolve_storage_history

    try:
        history = resolve_storage_history(config)
    except StorageConfigError as exc:
        return CheckResult(
            "storage_history",
            "fail",
            str(exc),
            fix="set storage.history to 'git' or 'none' in athenaeum.yaml",
        )
    from athenaeum.storage_settings import HISTORY_VALUES, resolve_storage_adapters

    overrides = [
        f"{name}={raw['history']}"
        for name, raw in sorted(resolve_storage_adapters(config).items())
        if raw.get("history") in HISTORY_VALUES
    ]
    suffix = f"; per-location overrides: {', '.join(overrides)}" if overrides else ""
    if history == "none":
        return CheckResult(
            "storage_history",
            "ok",
            "history: none (plain files; no history-based commands; undo is the undo area, "
            f"within librarian.undo_window_days){suffix}",
        )
    if has_repository(knowledge_dir):
        why = _unusable_repository(knowledge_dir)
        if why:
            return CheckResult(
                "storage_history",
                "warn",
                f"history: git, but {why}{suffix}",
                fix="check that git runs and reads the repository at the knowledge root "
                f"(`git fsck`){_UNBORN_ADVICE}, then run `athenaeum doctor` again",
            )
        return CheckResult("storage_history", "ok", f"history: git (repository present){suffix}")
    return CheckResult(
        "storage_history",
        "warn",
        "history: git, but there is no git repository at the knowledge root: "
        f"destructive operations will be refused{suffix}",
        fix=f"run `git init` in {knowledge_dir}, or set storage.history: none "
        "in athenaeum.yaml to keep plain files",
    )


def check_intake_roots(
    config: dict,
    store: StorageFacade,
    cache_dir: Path | None = None,
) -> CheckResult:
    """WARN for a linked folder under ``raw/`` the store will not read (athenaeum#3506).

    A symlinked ``raw/auto-memory/<scope>`` (or ``raw/auto-memory`` itself) is read
    only when ``storage.intake_roots`` lists that link and the folder it leads to.
    Reports every symlinked folder under ``raw/`` that is not listed, a listed entry
    that cannot be used or that no link leads to, a link stored inside a listed
    folder (never followed), and an installation whose first run has not recorded
    its links yet. Read-only: looks at directory entries and link targets, never at
    a file.
    """
    knowledge_dir = store.directory()
    from athenaeum.config_core import StorageConfigError
    from athenaeum.storage import intake_roots_status

    name = "intake_roots"
    try:
        found = intake_roots_status(config, knowledge_dir, cache_dir)
    except StorageConfigError as exc:
        return CheckResult(
            name, "fail", str(exc), fix="correct storage.intake_roots in athenaeum.yaml"
        )
    entries = "; ".join(f"link: {r.link}, target: {r.target}" for r in found.undeclared)
    # One YAML list item per folder, ready to paste under storage.intake_roots.
    paste = " ".join(
        "- " + json.dumps({"link": r.link, "target": r.target}) for r in found.undeclared
    )
    if not found.recorded and not found.unusable:
        if not found.undeclared and any(r.extra for r in found.usable):
            return CheckResult(
                name,
                "ok",
                f"{len(found.usable)} declared extra intake folder(s), read only "
                "(no linked intake folders recorded yet)",
            )
        if not found.undeclared:
            return CheckResult(
                name, "ok", "no linked intake folders (none recorded yet; nothing to read)"
            )
        return CheckResult(
            name,
            "warn",
            f"storage.intake_roots is absent and {len(found.undeclared)} linked folder(s) "
            f"under raw/ are not read until they are recorded: {entries}",
            fix="run `athenaeum run` once: it records the linked folders at the intake "
            "roots in storage.intake_roots (athenaeum.yaml), one time. Check the list it "
            "writes: every folder on it will be read",
        )
    problems = [
        f"{root.target if root.extra else root.link} is "
        f"{'a configured extra intake root' if root.extra else 'listed'} but not used: {why}"
        for root, why in found.unusable
    ]
    problems += [
        f"{root.link} is listed but no link there leads to its target; nothing is read"
        for root in found.unlinked
        if not root.extra
    ]
    problems += [
        f"{root.target} is a configured extra intake root that is no longer the directory "
        "it was checked as; nothing is read"
        for root in found.unlinked
        if root.extra
    ]
    problems += [
        f"{place} is a link stored inside a listed folder; it is never followed"
        for place in found.nested
    ]
    if found.undeclared:
        problems.append(
            f"{len(found.undeclared)} linked folder(s) under raw/ are not listed and are "
            f"refused: {entries}"
        )
    if problems:
        return CheckResult(
            name,
            "warn",
            "; ".join(problems),
            fix="list each folder you want read under storage.intake_roots in "
            "athenaeum.yaml (a `link` and a `target` per entry), or remove the link"
            + (f". To list them all, add under storage.intake_roots: {paste}" if paste else ""),
        )
    return CheckResult(
        name, "ok", f"{len(found.usable)} declared intake folder(s), read only"
    )


def _vault_records(
    root: Path,
    scope: str | None,
    *,
    unread: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Relative path -> frontmatter for each record under *root* (or its *scope* subdirectory).

    A record that cannot be read or parsed is added to *unread*, by path.
    """
    from athenaeum.models import has_unreadable_frontmatter, parse_frontmatter

    base = root / scope if scope else root
    records: dict[str, dict[str, Any]] = {}
    view = dir_view(base)
    if not view.present():
        return records
    for path in sorted(base / m.key.name for m in view.pages.list(hidden=True)):
        name = path.relative_to(base).as_posix()
        try:
            # A hidden listing also returns ``_schema/*.md``, which only ``schema`` reads.
            head, _, rest = name.partition("/")
            raw = view.schema.read(rest) if head.casefold() == "_schema" else view.pages.read(name)
            if raw is None:
                continue
            text = raw.decode("utf-8")
            meta, _body = parse_frontmatter(text)
        except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
            if unread is not None:
                unread.add(str(path.relative_to(root)))
            continue
        if unread is not None and has_unreadable_frontmatter(text):
            unread.add(str(path.relative_to(root)))
        records[str(path.relative_to(root))] = meta if isinstance(meta, dict) else {}
    return records


def _held(meta: dict[str, Any], field: str) -> set[str]:
    raw = meta.get(field)
    if raw is None:
        return set()
    return {str(v).strip() for v in (raw if isinstance(raw, list) else [raw])}


#: How many unread files a row names.
_UNREAD_NAMED = 20


def _some(names: list[str]) -> str:
    """*names* for a row, the first :data:`_UNREAD_NAMED` of them."""
    more = len(names) - _UNREAD_NAMED
    return "; ".join(names[:_UNREAD_NAMED]) + (f"; and {more} more" if more > 0 else "")


def _counted(places: list[str]) -> str:
    """How many of *places* each distinct one is, without naming a record."""
    return "; ".join(f"{place}: {count}" for place, count in sorted(Counter(places).items()))


def check_multi_target_divergence(
    config: dict,
    store: StorageFacade,
) -> CheckResult:
    """FAIL for a config that still lists several destinations, naming the copies left.

    A route has one destination (athenaeum#3526); a config listing several is refused
    at load. This check still reads such a config, for one release, so the copies it
    left can be found: reads used the first destination, and a record on any later one
    is a leftover. They are counted, never named or quoted; one the first destination
    lacks, or a value of a named field it lacks, is counted as ``only on`` that location,
    because removing that copy would lose it. The fix lists them locally. Read-only.
    """
    knowledge_dir = store.directory()
    from athenaeum.storage import (
        StorageConfigError,
        legacy_multi_destination_routes,
        target_root,
    )

    try:
        routes = legacy_multi_destination_routes(config)
    except StorageConfigError as exc:
        return CheckResult("multi_target_divergence", "skip", f"storage config invalid: {exc}")
    if not routes:
        return CheckResult(
            "multi_target_divergence", "ok", "no rule names more than one destination"
        )
    problems: list[str] = []
    unread: set[tuple[str, str]] = set()
    listing: list[str] = []
    for route in routes:
        kept = route.to[0]
        problems.append(
            f"{route.rule_name} names {len(route.to)} destinations {list(route.to)}; keep {kept!r}"
        )
        klass = route.sensitivity_class
        #: location -> where the store keeps it, for the command that lists records
        roots: dict[str, Path] = {}

        def records_of(location: str, klass: str | None = klass) -> dict[str, dict[str, Any]]:
            root = roots[location] = target_root(location, config, knowledge_dir)
            missed: set[str] = set()
            try:
                scope = f"sensitivity/{klass}" if klass else None
                return _vault_records(root, scope, unread=missed)
            except (AccessDenied, local.LocalRefusal, BackendKeyError):
                raise
            except PermissionError as exc:
                if not exc.errno:
                    raise
                missed.add("(a folder that could not be listed)")
                return {}
            finally:
                unread.update((location, rel) for rel in missed)

        try:
            primary = records_of(kept)
            for name in dict.fromkeys(n for n in route.to[1:] if n != kept):
                # counts only; the fix gives the command that lists them
                left: Counter[str] = Counter()
                for rel, meta in records_of(name).items():
                    if rel not in primary:
                        left[f"record(s) only on {name!r}, not on {kept!r}"] += 1
                        continue
                    lacking = [
                        f for f in route.fields or () if _held(meta, f) - _held(primary[rel], f)
                    ]
                    for field in lacking:
                        left[
                            f"record(s) with value(s) of {field!r} only on {name!r}, "
                            f"not on {kept!r}"
                        ] += 1
                    if not lacking:
                        left[f"leftover copy(ies) on {name!r}"] += 1
                if left:
                    problems.extend(f"{count} {what}" for what, count in sorted(left.items()))
                    one, other = (shlex.quote(str(roots[each])) for each in (kept, name))
                    listing.append(f"`diff -rqs {one} {other}`")
        except StorageConfigError as exc:
            problems.append(f"{route.rule_name}: {exc}")
    if unread:
        problems.append(
            f"{len(unread)} record(s) could not be read, so this list may be short: "
            + _counted([location for location, _ in unread])
        )
    kept_names = ", ".join(f"`to: [{r.to[0]}]`" for r in routes)
    return CheckResult(
        "multi_target_divergence",
        "fail",
        "; ".join(problems),
        fix=f"set one destination per rule ({kept_names}), copy anything marked 'only on' into "
        "it first, then delete the leftover copies on the other destinations"
        + ("; to list them on this machine: " + ", ".join(listing) if listing else ""),
    )


@offline_git()
def check_raw_values_in_history(
    config: dict,
    store: StorageFacade,
) -> CheckResult:
    """WARN listing committed raw files that hold a routed or discarded value (athenaeum#3178),
    or that git could not read (athenaeum#4508).

    By path and class only, never a value, so an operator can see what history
    holds. Reads each raw file as committed at ``HEAD``; a value that an earlier
    commit held and a later one removed is not listed. Read-only.
    """
    from athenaeum.raw_screening import (
        FILTERED_CLASS,
        LOOP_CLASS,
        PARENT_GIT_CLASS,
        PRIVATE_TYPE_CLASS,
        REFUSED_CLASS,
        UNLISTED_CLASS,
        UNPLACED_CLASS,
        UNREAD_CLASS,
        UNREADABLE_BLOCK_CLASS,
        committed_raw_with_values,
    )

    if not rules_configured(config):
        return CheckResult(
            "raw_values_in_history", "ok", "no routing or discard rule is configured"
        )
    found = committed_raw_with_values(config, store)
    if not found:
        return CheckResult(
            "raw_values_in_history",
            "ok",
            "in the last commit no raw file holds a routed or discarded value, or gives a type "
            "kept in a private place; earlier commits are not read",
        )
    holding: list[str] = []
    unread: list[str] = []
    unlisted: list[str] = []
    closed: list[str] = []
    if found[0][1] == [PARENT_GIT_CLASS]:
        return CheckResult(
            "raw_values_in_history",
            "warn",
            f"{found[0][0]} is a parent folder with a .git that git did not read, so any "
            "history there was not looked at",
            fix=_parent_git_advice(found[0][0], "the knowledge folder"),
        )
    refused = broken = linked = False
    filtered: list[str] = []
    typed: list[str] = []
    loops: list[str] = []
    blocks: list[str] = []
    for shown, classes in found:
        refused = refused or REFUSED_CLASS in classes
        broken = broken or classes in ([UNREAD_CLASS], [UNLISTED_CLASS])
        linked = linked or classes == [UNPLACED_CLASS]
        if classes == [FILTERED_CLASS]:
            filtered.append(shown)
        elif classes == [LOOP_CLASS]:
            loops.append(shown)
        elif classes == [REFUSED_CLASS, UNLISTED_CLASS]:
            closed.append(shown)
        elif classes == [UNLISTED_CLASS]:
            unlisted.append(shown)
        elif classes in ([UNREAD_CLASS], [REFUSED_CLASS], [UNPLACED_CLASS]):
            unread.append(shown)
        elif classes == [PRIVATE_TYPE_CLASS]:
            typed.append(shown)
        elif classes == [UNREADABLE_BLOCK_CLASS]:
            blocks.append(shown)
        else:
            holding.append(f"{shown} ({', '.join(classes)})")
    problems: list[str] = []
    fixes: list[str] = []
    if typed:
        problems.append(
            f"{len(typed)} committed raw file(s) give a type kept in a private place: "
            + _some(typed)
        )
    if blocks:
        problems.append(
            f"the frontmatter of {len(blocks)} committed raw file(s) cannot be read, so each may "
            f"give a type kept in a private place: {_named(blocks)}"
        )
        fixes.append(UNREADABLE_ADVICE)
    if holding:
        problems.append(
            f"{len(holding)} committed raw file(s) hold a routed or discarded value: "
            + "; ".join(holding)
        )
    if holding or typed:
        fixes.append(
            "a value already committed stays in history; screening a file does not rewrite "
            "commits that hold it"
        )
    if unread:
        problems.append(f"{len(unread)} committed raw file(s) could not be read: {_some(unread)}")
    if loops:
        problems.append(f"{len(loops)} committed link(s) lead back to themselves: {_some(loops)}")
        fixes.append("replace a link that leads back to itself with the folder it was for")
    if unlisted:
        problems.append(
            f"git could not list what is committed under: {', '.join(unlisted)} "
            "(none of it was checked)"
        )
    if closed:
        problems.append(
            f"this caller may not read what is committed under: {', '.join(closed)} "
            "(none of it was checked)"
        )
    if broken:
        fixes.append(
            "check that git runs and reads this repository (`git fsck`; doctor does not "
            f"fetch what a partial clone lacks){_UNBORN_ADVICE}; then run `athenaeum doctor` "
            "again"
        )
    if filtered:
        problems.append(
            f"{len(filtered)} committed raw file(s) were not read, because the parent "
            f"repository filters them and doctor does not run its filters: {_some(filtered)}"
        )
        fixes.append(
            "to have them read, give the knowledge folder a repository of its own "
            "(`git init` there)"
        )
    if linked:
        fixes.append(
            "if a file named here is a link that leads out of the repository, it is never "
            "read: to end this warning, take it out of git (`git rm --cached <path>`), "
            "list it in .gitignore and commit"
        )
    if refused:
        fixes.append(f"what this caller may not read: {REFUSED_CLASS}")
    return CheckResult(
        "raw_values_in_history", "warn", "; ".join(problems), fix="; ".join(fixes)
    )


@offline_git()
def check_attribution_files(config: dict, store: StorageFacade) -> CheckResult:
    """WARN when private attribution files are uncommitted, misplaced or in git history,
    FAIL when their key cannot be used.

    The key that protects the hashes of contact values, and the parked values, stay out of
    athenaeum's commits while no private location is configured, so this machine holds the
    only copy. Commits made before that rule, or by hand, may still hold them. Reports
    counts and folders, never a value or the key. Read-only.
    """
    from athenaeum.pii import PII_ENTITY_CLASS
    from athenaeum.pii_attribution import count_suspects_with_value, require_usable_key
    from athenaeum.storage import (
        AttributionKeyError,
        StorageConfigError,
        describe_attribution_files,
    )

    name = "attribution_files"
    try:
        found = describe_attribution_files(store, config, PII_ENTITY_CLASS)
        old = count_suspects_with_value(store, config)
    except StorageConfigError as exc:
        return CheckResult(name, "skip", f"the storage settings cannot be used: {exc}")
    except (AccessDenied, local.LocalRefusal, BackendKeyError):
        raise  # run_checks reports a refusal
    except OSError as exc:
        return CheckResult(
            name,
            "warn",
            f"attribution files could not be looked for ({type(exc).__name__})",
            fix="let this user read wiki/ and excluded/, then run `athenaeum doctor` again",
        )
    problems: list[str] = []
    fixes: list[str] = []
    for folder in found.git_unread:
        problems.append(
            f"git could not read the repository at {folder}, so what it tracks and what "
            "its commits hold was not fully checked"
        )
        holder = next((p for p in (folder, *folder.parents) if has_repository(p)), folder)
        if holder != folder:
            fixes.append(
                f"{holder} is a parent folder with a .git that git did not read: "
                + _parent_git_advice(str(holder), str(folder))
            )
        else:
            fixes.append(
                f"check that git runs and reads that repository (`git fsck`){_UNBORN_ADVICE}"
            )
    for folder in found.shallow:
        problems.append(
            f"the repository at {folder} is a shallow clone, so older commits were not looked at"
        )
        fixes.append("run `git fetch --unshallow` there, then `athenaeum doctor` again")
    unusable = False
    try:
        require_usable_key(store, config)
    except AttributionKeyError as exc:
        unusable = True
        problems.append(str(exc))
        fixes.append("restore the key file from a backup, or let this user read and move it")
    for count, folder in ((found.in_history, "wiki/"), (found.fallback_in_history, "excluded/")):
        if count:
            problems.append(
                f"earlier commits hold {count} private attribution file(s) under {folder} "
                "(`_attribution*`): parked contact values, or the key that protects their hashes"
            )
    if found.in_history or found.fallback_in_history:
        fixes.append(
            "if anyone else can read this repository or a remote it was pushed to, treat the key "
            "and those values as disclosed; removing them from old commits means rewriting "
            "history, which athenaeum does not do"
        )
    if found.in_wiki:
        problems.append(f"{found.in_wiki} attribution file(s) are still in wiki/")
        fixes.append(
            "the next `athenaeum run` moves them and takes them out of what git tracks from "
            "then on; until then no change to them is committed"
        )
    if found.fallback and found.files:
        problems.append(
            f"{found.files} private attribution file(s) are in {found.root}, on this machine "
            "only: no private location is configured, so athenaeum leaves them out of every "
            "commit it makes"
        )
        if not found.ignored:
            problems.append(
                f"{found.root / '.gitignore'} does not list them, so a commit you make by hand "
                "would include them"
            )
            fixes.append("the next `athenaeum run` puts the rules back in that file")
        fixes.append(
            "back it up outside this repository, or set storage.mapping.pii in athenaeum.yaml "
            "to a location outside this repository that you keep private (`pii: excluded` "
            "names this same folder and makes athenaeum commit the files)"
        )
    if found.cards_in_history:
        problems.append(
            f"earlier commits hold {found.cards_in_history} file(s) of values taken off a page, "
            f"under {found.cards_root}"
        )
        fixes.append(
            "if anyone else can read this repository or a remote it was pushed to, treat those "
            "values as disclosed"
        )
    if found.cards:
        problems.append(
            f"{found.cards} file(s) of values taken off a page are in {found.cards_root}, on "
            "this machine only: no setting names a place for the rule that withheld them, so "
            "athenaeum leaves them out of every commit it makes"
        )
        fixes.append(
            "back up excluded/ outside this repository, or name a private location for them in "
            "athenaeum.yaml (storage.mapping.pii for contact details; a route for one page type "
            "names none for a rule)"
        )
    if found.cards_tracked:
        problems.append(
            f"git already tracks {found.cards_tracked} of those; athenaeum commits no change "
            "to them"
        )
    if found.tracked:
        problems.append(
            f"git already tracks {found.tracked} of those in excluded/; it keeps the versions "
            "that are committed, and athenaeum commits no change to them"
        )
    for source, count in found.skipped:
        problems.append(
            f"git ignores {count} private file(s) athenaeum writes where the settings chose "
            f"to keep them (rule in {source}), so no commit includes them"
        )
        fixes.append(
            f"if they should be committed, take the lines that match them out of {source}; "
            "athenaeum takes out only lines it wrote. If you leave them out on purpose, keep "
            "them in a folder outside any git repository instead (the location the settings "
            "name for them), which ends this warning"
        )
    if found.kept_keys:
        problems.append(
            f"{found.kept_keys} other key(s) are kept in {found.root / '_attribution'} as "
            "`_key.from-*`; the one in use is `_key`"
        )
        fixes.append("keep them: they still match hashes logged under them")
    waiting = (
        f"{old} parked value(s) are still stored in their suspect file; each `athenaeum run` "
        "changes some of these files to name the private record instead"
    )
    if not problems:
        detail = "no attribution file is misplaced or uncommitted"
        if found.committed and found.files:
            detail += (
                f"; the {found.files} in {found.root}, the location storage.mapping.pii names, "
                "are inside this repository, so every commit and push includes them"
            )
        return CheckResult(name, "ok", f"{detail}; {waiting}" if old else detail)
    if old:
        problems.append(waiting)
    return CheckResult(
        name, "fail" if unusable else "warn", "; ".join(problems), fix="; ".join(fixes)
    )


def check_queue_values(config: dict, store: StorageFacade) -> CheckResult:
    """WARN with a count when files of the review queue hold values the privacy rules withhold.

    New text is withheld when it is written; files from before that keep what they have
    until the owner runs the command. Reports counts and file names. Read-only.
    """
    from athenaeum.pending_merges_pii import scrub_pending_merges
    from athenaeum.queue_scrub import queue_path, scrub_queue
    from athenaeum.storage import StorageConfigError, side_view

    name = "queue_values"
    try:
        found = scrub_queue(store, config)
        merges = scrub_pending_merges(
            side_view(store, "wiki").root / "_pending_merges.md", apply=False, config=config
        )
    except StorageConfigError as exc:
        return CheckResult(name, "skip", f"the privacy or storage settings cannot be used: {exc}")
    except (AccessDenied, local.LocalRefusal, BackendKeyError):
        raise  # run_checks reports a refusal
    except (OSError, ValueError) as exc:
        return CheckResult(
            name,
            "warn",
            f"the files of the review queue could not be looked through ({type(exc).__name__})",
            fix="let this user read wiki/, then run `athenaeum doctor` again",
        )
    counts = {queue_path(file): count for file, count in found.values.items()}
    if merges.values_redacted:
        counts["wiki/_pending_merges.md"] = merges.values_redacted
    total = sum(counts.values()) + found.waiting + found.left
    if not total:
        detail = "no private values to withhold in the files of the review queue"
        if found.in_answers:
            detail += f"; {found.in_answers} in answers somebody typed, which stay"
        return CheckResult(name, "ok", detail)
    parts = [f"{file} ({count})" for file, count in sorted(counts.items())]
    if found.waiting:
        parts.append(f"answered questions not applied yet ({found.waiting})")
    if found.left:
        parts.append(f"text the command leaves for you to look at ({found.left})")
    return CheckResult(
        name,
        "warn",
        f"{total} private value(s) in the files of the review queue: {', '.join(parts)}",
        fix="run `athenaeum decisions scrub-pii` to see the counts, then again with --apply; "
        "earlier commits keep what they hold",
    )


def check_quarantined_journals(
    store: StorageFacade,
) -> CheckResult:
    """WARN with a count and the ids of transaction journals set aside (athenaeum#3238).

    A journal is set aside when it cannot be decoded or can never be applied (a
    namespace its location no longer maps). Each one keeps the original journal and
    the reason; its page targets stay protected from the vault sweep. Read-only.
    """
    knowledge_dir = store.directory()
    from athenaeum.storage import quarantined_journals

    ids = quarantined_journals(knowledge_dir)
    if not ids:
        return CheckResult("quarantined_journals", "ok", "no quarantined transaction journals")
    return CheckResult(
        "quarantined_journals",
        "warn",
        f"{len(ids)} transaction journal(s) set aside and not replayed: {', '.join(ids)}",
        fix="read each journal:quarantine/<id> object (it holds the reason and the original "
        "journal), settle the pages it names, then delete it; once the cause is fixed, "
        "store.requeue_journal(<id>) puts it back for the next replay",
    )


def check_deferred_journals(
    store: StorageFacade,
    *,
    now: float | None = None,
    threshold: float | None = None,
) -> CheckResult:
    """WARN with the id, age and deferral count of transaction journals stuck pending.

    A commit deletes its journal within moments. One still pending after the threshold
    (an hour by default) belongs to an owner that is gone and keeps failing to replay
    (a permission error, a full disk), or touches a location no caller that took the
    ``txn`` lease could reach. A permission error is set aside after a few attempts
    (see ``quarantined_journals``). Read-only (athenaeum#3453).
    """
    knowledge_dir = store.directory()
    from athenaeum.storage import DEFERRED_REPORT_SECONDS, deferred_journals

    limit = DEFERRED_REPORT_SECONDS if threshold is None else threshold
    stuck = deferred_journals(knowledge_dir, now=now, threshold=limit)
    if not stuck:
        return CheckResult("deferred_journals", "ok", "no transaction journal stuck pending")
    listing = ", ".join(
        f"{txn_id} ({age / 3600:.1f}h, {count} deferral(s))" for txn_id, age, count in stuck
    )
    return CheckResult(
        "deferred_journals",
        "warn",
        f"{len(stuck)} transaction journal(s) pending for over {limit / 3600:g}h: {listing}",
        fix="read each journal:txn/<id> object, find why its steps fail (permissions, disk, a "
        "location nobody can reach), fix that, and let the next lease acquisition replay it",
    )


def check_settings_file(
    config: dict[str, Any], knowledge_dir: Path | None = None
) -> list[CheckResult]:
    """A failed row when *config* stands in for an ``athenaeum.yaml`` that cannot be used."""
    from athenaeum.config_core import UnusableConfig

    if not isinstance(config, UnusableConfig):
        from athenaeum.storage import settings_notes

        notes = [] if knowledge_dir is None else settings_notes(knowledge_dir)
        return [
            CheckResult(
                "settings_file",
                "warn",
                note,
                fix="correct athenaeum.yaml, then run `athenaeum doctor` again",
            )
            for note in notes
        ]
    return [
        CheckResult(
            "settings_file",
            "fail",
            f"{config.reason}; the default settings are used, and nothing is compiled, "
            "written to the store or committed until it is fixed",
            fix="correct athenaeum.yaml, then run `athenaeum doctor` again",
        )
    ]


def check_wiki_folder(folder: Path) -> CheckResult:
    """FAIL when the store's ``wiki/`` *folder* is a link (athenaeum#4341).

    ``athenaeum run`` and ``athenaeum drain`` refuse one before they write anything, so
    this row says so with the sentence they print. A knowledge root that is itself a
    link is accepted.
    """
    from athenaeum.layout_migrate import linked_wiki_message

    reason = linked_wiki_message(folder)
    if reason is None:
        return CheckResult("wiki_folder", "ok", "wiki/ is not a link")
    return CheckResult(
        "wiki_folder",
        "fail",
        f"{reason} `athenaeum run` and `athenaeum drain` refuse to start",
        fix=f"replace the link {folder} with a real folder that holds the pages",
    )


def check_storage_layout(
    store: StorageFacade,
    cache_dir: Path | None = None,
) -> CheckResult:
    """FAIL when ``athenaeum storage migrate`` has a pending step with something to move.

    The same test ``athenaeum run`` refuses on (athenaeum#3674): the layout stamp in
    store ``state`` is older than this release's layout version AND a pending step's
    detector finds a location still in a legacy form. So this row fails exactly when
    the nightly run would be refused, and names the command that clears it. A fresh
    store, a migrated store, and a store with nothing to move are "ok". Read-only:
    it reads the stamp and runs each pending step's ``detect``, which writes nothing
    (:func:`athenaeum.layout_migrate.plan`); it never stamps or moves.
    """
    knowledge_dir = store.directory()
    from athenaeum import layout_migrate

    name = "storage_layout"
    command = layout_migrate.MIGRATE_COMMAND
    if not layout_migrate.registered_steps():
        return CheckResult(name, "ok", "no storage migrate step in this release")
    from athenaeum.config_core import resolve_cache_dir

    resolved_cache = resolve_cache_dir(cache_dir)
    try:
        inside = local.is_within(resolved_cache, knowledge_dir)
    except local.LocalRefusal:
        inside = True  # not provably outside the store, as the run check treats it
    if inside:
        return CheckResult(
            name,
            "fail",
            f"the cache dir {resolved_cache} is inside the knowledge root {knowledge_dir}; "
            "`athenaeum run` and `athenaeum storage migrate` refuse to start",
            fix="set ATHENAEUM_CACHE_DIR to a directory outside the knowledge root",
        )
    target = layout_migrate.current_layout_version()
    try:
        plan = layout_migrate.plan(layout_migrate.open_context(store, cache_dir))
    except layout_migrate.LayoutStampError as exc:
        return CheckResult(
            name,
            "fail",
            f"{exc}; `athenaeum run` refuses because it cannot tell whether the store "
            "is migrated",
            fix=f"inspect wiki/{layout_migrate.LAYOUT_STAMP_NAME} in the knowledge root",
        )
    except Exception as exc:  # noqa: BLE001 -- a diagnostic reports, it never crashes
        # The store could not be opened or read (a broken repository, an invalid
        # storage config). Other rows name that cause; this one cannot decide.
        return CheckResult(name, "skip", f"could not read the store to check: {exc}")
    if plan.moves:
        steps = ", ".join(step.name for step, _ in plan.steps)
        return CheckResult(
            name,
            "fail",
            f"layout version {plan.stamped} of {target}: {plan.moves} location(s) still "
            f"in a form this release no longer reads ({steps}); `athenaeum run` refuses "
            "until they are moved",
            fix=f"run `{command}` to see what would move, then `{command} --apply`",
        )
    if plan.needs_stamp:
        return CheckResult(
            name,
            "ok",
            f"nothing to move (layout version {plan.stamped} recorded, this release's is "
            f"{target}; `{command} --apply` records it)",
        )
    return CheckResult(name, "ok", f"layout version {plan.stamped} (current)")


def check_access_log(cache_dir: Path) -> CheckResult:
    """The access decision log: WARN when unsealed, FAIL when it refuses appends.

    Reads the head record and every row after it, ignoring the saved append cursor,
    and holds the writers' lock while it does. It also reads the closed segments,
    outside the lock, and the sealed rows of the active file for a torn line.
    ``athenaeum access log verify`` walks the whole chain (athenaeum#4160).
    """
    from athenaeum.access import (
        TORN,
        UNSEALED_CAUTION,
        closed_stray,
        log_status,
        reseal_would_repair,
    )

    status = log_status(cache_dir=cache_dir, use_cursor=False)
    if status.torn and status.state != "broken":
        return CheckResult(
            "access_log",
            "warn",
            f"the access decision log is unsealed: {TORN}. It keeps recording; "
            f"{status.unsealed} unsealed row(s) after seq {status.sealed}",
            fix=(
                f"{UNSEALED_CAUTION} `athenaeum access log reseal` shows what would be "
                "removed and sealed; `athenaeum access log reseal --apply` does it"
                if reseal_would_repair(cache_dir=cache_dir)
                else "a re-seal cannot repair it; `athenaeum access log verify` names the line"
            ),
        )
    if status.head_note_lost:
        return CheckResult(
            "access_log",
            "fail",
            f"the access decision log is broken: {status.problem}. An athenaeum process "
            "from a release without log archiving is still writing; restart it",
            fix="restart that process, then run `athenaeum access log reseal`: it shows "
            "what was removed, and offers the repair only when the rest agrees",
        )
    if status.state == "broken":
        return CheckResult(
            "access_log",
            "fail",
            f"the access decision log is broken: {status.problem}",
            fix="run `athenaeum access log verify` to find the row",
        )
    segment = closed_stray(cache_dir=cache_dir)
    if segment is not None:
        return CheckResult(
            "access_log",
            "warn",
            f"closed segment {segment} of the access decision log holds a line that is "
            "not a row, so `verify` fails; a re-seal does not change a closed segment",
            fix="run `athenaeum access log verify` to see it",
        )
    if status.state == "unsealed":
        return CheckResult(
            "access_log",
            "warn",
            f"the access decision log is unsealed: sealed through seq {status.sealed}, "
            f"{status.unsealed} unsealed row(s) after it",
            fix=f"{UNSEALED_CAUTION} `athenaeum access log reseal` lists them; "
            "`athenaeum access log reseal --apply` seals them",
        )
    return CheckResult(
        "access_log",
        "ok",
        "the head record matches the newest rows (`athenaeum access log verify` walks "
        "the whole chain)",
    )


def check_access_rows_lost(cache_dir: Path) -> CheckResult:
    """Rows the owner's local work went on without, in the last day (athenaeum#4160)."""
    from athenaeum.hook_status import read_recent_events

    name = "access_rows_lost"
    rows = read_recent_events(cache_dir, "access_row_lost")
    if not rows:
        return CheckResult(name, "ok", "no access record was lost in the last day")
    said = "; ".join(dict.fromkeys(str(row.get("detail")) for row in rows))
    return CheckResult(
        name,
        "warn",
        f"access records could not be written and local work went on: {said}",
        fix="check that the cache folder is writable and has room; see `access_log` above",
    )


def check_access_ledgers(cache_dir: Path, config: dict[str, Any] | None) -> CheckResult:
    """Each access ledger's live and archived size, and the bound in force (athenaeum#4171).

    WARN when a ledger is over its size bound: segments leave it only while the
    decision log is sealed and as rows are appended.
    """
    from athenaeum.config import resolve_access_own_reads
    from athenaeum.storage import Bounds, Segments

    bounds = Bounds.from_config(config)
    parts = []
    over = False
    for label, chain in (("decision log", "main"), ("audit ledger", None)):
        log = Segments(cache_dir, chain)
        try:
            live, archived = log.live_bytes(), log.archived_bytes()
        except Exception as exc:  # noqa: BLE001 - a check reports, it never crashes
            return CheckResult(
                "access_ledgers", "warn", f"the access {label} cannot be sized: {exc}"
            )
        over = over or bool(bounds.max_bytes and live > bounds.max_bytes)
        parts.append(f"{label} {live} bytes live, {archived} archived")
    size = f"{bounds.max_bytes} bytes" if bounds.max_bytes else "no size bound"
    age = f"{bounds.max_age_days:g} days" if bounds.max_age_days else "no age bound"
    own = resolve_access_own_reads(config)
    if own == "counts":
        # a store that writes ``audit_reads: true`` keeps a row per read
        from athenaeum.access import PolicyError, load_policy

        try:
            stores = load_policy(config).stores
        except PolicyError:  # a broken policy refuses every read; nothing to add
            stores = {}
        rows = sorted(
            name for name, block in stores.items() if block.get("audit_reads") is True
        )
        if rows:
            own = f"counts, except as rows on {', '.join(rows)} (audit_reads: true)"
    from athenaeum.access import archive_status

    waiting = [
        status
        for status in archive_status(cache_dir=cache_dir, bounds=bounds)
        if status.refused or status.bytes
    ]
    detail = (
        f"{'; '.join(parts)}. Each ledger keeps {size} and {age}, then "
        f"{bounds.at_limit}s the oldest segment; own reads recorded as {own}"
    )
    stuck = [status for status in waiting if status.refused or status.large]
    detail = " ".join([detail, *(status.describe() for status in waiting)])
    return CheckResult("access_ledgers", "warn" if over or stuck else "ok", detail)


def _checks_without_store(
    reason: str,
    config: dict | None,
    *,
    fix: str = "fix the storage settings in athenaeum.yaml (or the knowledge root)",
    cache_dir: Path | None,
    claude_config_dir: Path | None,
    home: Path | None,
    cli_parser: Callable[[], Any] | None,
    wiki_folder: Path,
    project_dir: Path | None = None,
) -> list[CheckResult]:
    """What can still be checked when the knowledge store cannot be opened (athenaeum#3919).

    The first row is the failure itself. The rest read the install, and *config* when
    the settings themselves could be read (``None`` otherwise).
    """
    from athenaeum.config_core import resolve_cache_dir

    resolved_cache_dir = local.probe(resolve_cache_dir(cache_dir)).resolved
    resolved_claude_dir = local.probe(
        (claude_config_dir or default_claude_config_dir()).expanduser()
    ).resolved
    plugin = find_plugin_install(resolved_claude_dir, project_dir=project_dir)
    mcp_result = check_mcp_registered(resolved_claude_dir, home=home, plugin=plugin)
    return [
        CheckResult(
            "knowledge_store",
            "fail",
            f"the knowledge store could not be opened, so its checks were skipped: {reason}",
            fix=f"{fix}, then run `athenaeum doctor` again",
        ),
        check_wiki_folder(wiki_folder),
        check_package_version(),
        check_interpreter_version(),
        mcp_result,
        check_mcp_packages(mcp_result, plugin=plugin),
        check_hooks_present(resolved_claude_dir, plugin=plugin, project_dir=project_dir),
        check_index_rebuild(resolved_cache_dir),
        check_vector_health(resolved_cache_dir),
        check_last_compile(resolved_cache_dir),
        check_ingest_set_aside(resolved_cache_dir),
        check_run_lock(wiki_folder.parent, config),
        check_schedule_state(home=home),
        check_interval_schedule_state(home=home),
        check_service_unit_flags(home=home, cli_parser=cli_parser),
        check_page_dedup(),
        check_access_log(resolved_cache_dir),
        check_access_ledgers(resolved_cache_dir, config),
        check_access_rows_lost(resolved_cache_dir),
    ] + (
        []
        if config is None
        else [
            check_key_mode(config, resolved_cache_dir),
            check_search_index(resolved_cache_dir, config),
            check_exact_name_index(resolved_cache_dir, config),
            check_witness_package(config, resolved_cache_dir),
            check_witness_hook_errors(config, resolved_cache_dir),
            check_removed_config_keys(config),
            check_spend_limits(config),
            check_trust_policy(config),
            check_placement_conflicts(config),
            *check_sensitivity_routing(config),
            *check_class_route_deprecation(config),
            *check_unlooked_contact_values(config),
            *check_sleeping_privacy_rules(config),
            *check_privacy_holds(resolved_cache_dir),
            check_unmarked_vault_locations(config),
        ]
    )


#: The checks that read much of a large store, and what each goes through.
_LONG_CHECKS: dict[str, str] = {
    "held_notes": "looking at the pages",
    "undeclared_vault_data": "reading the contact records",
    "contact_record_owner": "comparing the contact records with the pages",
    "do_not_email_marks": "looking for do-not-email marks",
    "raw_values_in_history": "reading the committed notes",
    "attribution_files": "going through the git history",
}
#: From how many pages on a store is large.
_MANY_PAGES = 2000


def _is_large(wiki: DirView | None) -> bool:
    """Whether *wiki* has many pages; not when it cannot be listed, which the checks say."""
    if wiki is None:
        return False
    try:
        return len(wiki.files.list(recursive=False, pattern="*.md")) >= _MANY_PAGES
    except (OSError, local.LocalRefusal, BackendKeyError):
        return False


def _refusable(name: str, check: Callable[[], CheckResult]) -> CheckResult:
    """*check*'s row, or a failed one when the store refuses the read it needs.

    The store is opened from its settings (athenaeum#3919), so a settings problem that
    refuses page reads shows here instead of ending the report.
    """
    from athenaeum.storage import AccessDenied

    try:
        return check()
    except AccessDenied as exc:
        return CheckResult(
            name,
            "fail",
            f"the knowledge store refused this check: {exc}",
            fix="fix the access or storage settings in athenaeum.yaml, then run "
            "`athenaeum doctor` again",
        )


#: How many seconds the figures may take after a ``run`` or ``ingest``, which then holds no
#: lock (athenaeum#4592).
FIGURES_LIMIT_SEC = 900
#: The same where the run lock is held: before the work of an ``ingest``.
FIGURES_LIMIT_UNDER_LOCK_SEC = 300

_UNMEASURED = ("not measured yet", "could not be measured")

#: The checks that read every page, by row name.
_PAGE_CHECKS: tuple[tuple[str, str], ...] = (
    ("page_relations", "check_page_relations"),
    ("merge_rejected_with_targets", "check_merge_rejected_with_targets"),
    ("folded_page_text", "check_folded_page_text"),
)


def _page_check(
    name: str,
    store: StorageFacade,
    pages: DirView | None,
    check: Callable[..., CheckResult],
    scan: bool,
    texts: WikiPages | None = None,
) -> CheckResult:
    """A check that reads every page: run with *scan*, else what it last found
    (athenaeum#4255). Over a wiki with no readable page it measures nothing. *texts* are
    the pages when the caller has read them."""
    from athenaeum.status import (
        OutOfTime,
        corpus_figures_age,
        figure_age,
        keep_check_figure,
        kept_check_figure,
        wiki_page_names,
        wiki_pages_read,
    )

    command = "`athenaeum doctor --scan`"
    if pages is None:
        return CheckResult(name, "skip", "could not be measured: the wiki cannot be opened")
    names = wiki_page_names(pages)
    if names == []:
        # An empty mount point looks like a new wiki: only a root that was never
        # measured is one.
        kept = kept_check_figure(pages.root, name)
        if kept is None and not corpus_figures_age(pages.root)[0]:
            return CheckResult(name, "ok", "no pages yet")
        before = ""
        if kept is not None:
            before = f"; before: {kept[1]}, as of {kept[2] or '?'} ({figure_age(kept[2])})"
        return CheckResult(
            name,
            "fail",
            f"the wiki shows no page now{before}",
            fix="check that the wiki folder is the one meant (an unmounted volume?)",
        )
    if scan:
        began = time.time() if texts is None else texts.began
        if texts is None:
            read = wiki_pages_read(pages, names or [])
        else:  # a page that came since is no page this measurement is about
            names = [each for each, _text in texts]
            read = sum(text is not None for _name, text in texts)
        if not read:
            return CheckResult(name, "skip", "could not be measured: no wiki page could be read")
        try:
            result = check(store) if texts is None else check(store, texts.text)
        except (PermissionError, OutOfTime):
            raise
        except Exception as exc:  # noqa: BLE001 - one bad page never ends the report
            return CheckResult(name, "skip", f"could not be measured: {type(exc).__name__}")
        # A check skips a page it cannot read, so its answer is then not kept.
        # the count before the colon: what follows it names pages
        if read == len(names or []):
            keep_check_figure(pages.root, name, result.status, result.detail.split(": ")[0], began)
        return result
    kept = kept_check_figure(pages.root, name)
    if kept is None:
        return CheckResult(name, "skip", f"not measured yet; run {command}")
    status, detail, at = kept
    return CheckResult(
        name,
        "ok" if status == "ok" else "warn" if status == "warn" else "fail",
        f"{detail}, as of {at or '?'} ({figure_age(at)})",
        fix="" if status == "ok" else f"run {command} to confirm a repair and name the pages",
    )


def refresh_kept_figures(
    store: StorageFacade,
    pages: DirView,
    *,
    deadline: float | None = None,
    only_if_stale: bool = False,
    before_work: bool = False,
) -> bool:
    """Keep what a default ``status`` and ``doctor`` show up to date, around ``run``
    and ``ingest`` (athenaeum#4255). Return whether a measurement was started.

    Nothing is started that the time left (*deadline*, a ``time.monotonic`` value)
    may not cover, judged by how long the last measurement took. With
    *only_if_stale* nothing is done while every figure is under a day old. With
    *before_work* (a tick about to compile) only figures older than three days are
    measured, and only when the time left covers the work after them too. A tick
    that did not save everything waits a day before it measures again. Never raises.

    The pages are read once for all figures. The measurement stops between two pages after
    :data:`FIGURES_LIMIT_SEC`, with *before_work* :data:`FIGURES_LIMIT_UNDER_LOCK_SEC`, or at
    *deadline*. The figures it has not reached stay as they were, ``status`` names them, and
    the next measurement begins with them.
    """
    from athenaeum.status import (
        CORPUS_FIGURES,
        OutOfTime,
        _top_level_page_text,
        clear_refresh_attempt,
        corpus_figures_age,
        figure_is_stale,
        kept_check_figure,
        record_refresh_attempt,
        refresh_attempted,
        refresh_corpus_figures,
        unreached_figures,
        wiki_page_names,
    )

    try:
        wiki = pages.root
        at, seconds = corpus_figures_age(wiki)

        def due() -> bool:
            kept = [kept_check_figure(wiki, name) for name, _ in _PAGE_CHECKS]
            ages = [at, *("" if k is None else k[2] for k in kept)]
            return any(figure_is_stale(age) for age in ages)

        if before_work and not figure_is_stale(at, hours=72):
            return False
        if only_if_stale and not due():
            return False
        a_tick = only_if_stale or before_work
        if a_tick and refresh_attempted(wiki):
            return False
        if wiki_page_names(pages) == []:
            return False
        needed = max(2 * seconds, 60.0) if seconds else 120.0
        if before_work:
            needed *= 2

        def out_of_time() -> bool:
            return deadline is not None and deadline - time.monotonic() <= needed

        if out_of_time():
            return False
        checks = dict(_PAGE_CHECKS)
        before = [name for name in unreached_figures(wiki) if name in (*checks, CORPUS_FIGURES)]
        # the short ones first: the limit then costs the fewest figures
        left = list(dict.fromkeys([*before, *checks, CORPUS_FIGURES]))
        # recorded first, so a measurement that fails part way also waits a day
        if not record_refresh_attempt(wiki, before) and a_tick:
            return False
        started = time.monotonic()
        stop = started + (FIGURES_LIMIT_UNDER_LOCK_SEC if before_work else FIGURES_LIMIT_SEC)
        if deadline is not None:
            stop = min(stop, deadline)
        first, under_way = left[0], ""
        try:
            texts = _top_level_page_text(store, stop=stop)
            while left:
                under_way = left.pop(0)
                if under_way == CORPUS_FIGURES:
                    refresh_corpus_figures(store, wiki, texts, started)
                else:
                    check = globals()[checks[under_way]]
                    _page_check(under_way, store, pages, check, True, texts)
        except OutOfTime:
            # The one cut off is the next to begin with. But one that had all the time goes
            # last: it must not keep out the others.
            if under_way:
                left.insert(len(left) if first == under_way else 0, under_way)
            record_refresh_attempt(wiki, left)
            logging.getLogger(__name__).info(
                "status figures stopped after %.0f s; `athenaeum status --scan` and "
                "`athenaeum doctor --scan` measure them without a limit",
                time.monotonic() - started,
            )
            return True
        at, _ = corpus_figures_age(wiki)
        if due():
            record_refresh_attempt(wiki)
        else:
            clear_refresh_attempt(wiki)
        return True
    except Exception as exc:  # noqa: BLE001 - a figure never fails a run
        logging.getLogger(__name__).warning("status figures not refreshed: %s", type(exc).__name__)
        return False


@offline_git()
def run_checks(
    store: StorageFacade,
    *,
    cache_dir: Path | None = None,
    claude_config_dir: Path | None = None,
    fetch: FetchFn | None = None,
    home: Path | None = None,
    cli_parser: Callable[[], Any] | None = None,
    scan: bool = True,
    project_dir: Path | None = None,
    before_long: Callable[[str], None] | None = None,
) -> list[CheckResult]:
    """Run every check and return the full list (issue athenaeum#2298 AC1-AC3).

    With *scan* false the checks that read every page report their last
    measurement instead (athenaeum#4255).

    Read-only on the store (AC5): every argument is resolved exactly the way the
    hooks/MCP server already resolve it (:func:`athenaeum.storage.load_config`,
    :func:`athenaeum.config_core.resolve_cache_dir`, :func:`default_claude_config_dir`),
    and no check below writes anything. ``home`` (issue athenaeum#2304) is the
    same injection :func:`athenaeum.schedule.status` takes, defaulting to the
    real home directory; the MCP check (issue athenaeum#2594) reuses it to
    also search the home-level ``.claude.json`` real Claude Code versions
    write the user-scope registration to. ``project_dir`` is whose project and
    local Claude Code settings are read for the plugin (default:
    ``CLAUDE_PROJECT_DIR``, else the current directory). On a large store *before_long* is
    given a line before each check of :data:`_LONG_CHECKS`.
    """
    knowledge_dir = store.directory()
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.storage import load_config

    resolved_cache_dir = local.probe(resolve_cache_dir(cache_dir)).resolved
    resolved_claude_dir = local.probe(
        (claude_config_dir or default_claude_config_dir()).expanduser()
    ).resolved
    config = load_config(knowledge_dir, enforce_spend_ledger=False)

    try:
        wiki_view = dir_view(knowledge_dir / "wiki")
    except (AccessDenied, local.LocalRefusal, BackendKeyError):
        raise
    except PermissionError:  # closed to reading for now: the page checks say so
        wiki_view = None
    plugin = find_plugin_install(resolved_claude_dir, project_dir=project_dir)
    mcp_result = check_mcp_registered(resolved_claude_dir, home=home, plugin=plugin)
    say = before_long if before_long is not None and _is_large(wiki_view) else None

    def long(name: str, check: Callable[[], CheckResult]) -> CheckResult:
        if say is not None:
            say(f"{name}: {_LONG_CHECKS[name]}; this can take a while")
        return _refusable(name, check)

    return [
        *check_settings_file(config, knowledge_dir),
        check_package_version(fetch=fetch),
        check_interpreter_version(),
        mcp_result,
        check_mcp_packages(mcp_result, plugin=plugin),
        check_hooks_present(resolved_claude_dir, plugin=plugin, project_dir=project_dir),
        check_key_mode(config, resolved_cache_dir),
        check_search_index(resolved_cache_dir, config),
        check_exact_name_index(resolved_cache_dir, config),
        check_search_backend_package(_explicit_search_backend(store)),
        _refusable("relevance_policy", lambda: check_relevance_policy(store)),
        check_witness_package(config, resolved_cache_dir),
        check_witness_hook_errors(config, resolved_cache_dir),
        check_index_rebuild(resolved_cache_dir),
        check_vector_health(resolved_cache_dir),
        check_last_compile(resolved_cache_dir),
        check_ingest_set_aside(resolved_cache_dir),
        _refusable(
            "private_locations",
            lambda: check_private_locations(
                store, config, knowledge_dir / "wiki", resolved_cache_dir
            ),
        ),
        long("held_notes", lambda: check_held_notes(store, config, knowledge_dir / "wiki")),
        _refusable("queue_files", lambda: check_queue_files(store, config, knowledge_dir)),
        _refusable("unreadable_labels", lambda: check_unreadable_labels(store, config)),
        check_batch_request_errors(store, config),
        check_run_lock(knowledge_dir, config),
        check_schedule_state(home=home),
        check_interval_schedule_state(home=home),
        check_service_unit_flags(home=home, cli_parser=cli_parser),
        _refusable("access_operator", lambda: check_access_operator(store, config)),
        _refusable("local_drops", lambda: check_local_drops(store, config, scan=scan)),
        _refusable(
            "page_relations",
            lambda: _page_check("page_relations", store, wiki_view, check_page_relations, scan),
        ),
        _refusable(
            "merge_rejected_with_targets",
            lambda: _page_check(
                "merge_rejected_with_targets",
                store,
                wiki_view,
                check_merge_rejected_with_targets,
                scan,
            ),
        ),
        _refusable(
            "folded_page_text",
            lambda: _page_check(
                "folded_page_text", store, wiki_view, check_folded_page_text, scan
            ),
        ),
        _refusable("name_comparison", lambda: check_name_comparison(store)),
        check_removed_config_keys(config),
        check_page_dedup(),
        check_spend_limits(config),
        check_trust_policy(config),
        check_placement_conflicts(config),
        *check_sensitivity_routing(config),
        *check_class_route_deprecation(config),
        *check_unlooked_contact_values(config),
        *check_sleeping_privacy_rules(config),
        *check_privacy_holds(resolved_cache_dir),
        _refusable("allowlist", lambda: check_allowlist(store)),
        _refusable("privacy_questions", lambda: check_privacy_questions(config, store)),
        check_unmarked_vault_locations(config),
        check_pages_kept_elsewhere(config, knowledge_dir / "wiki"),
        _refusable(
            "memory_pages_of_picked_files",
            lambda: check_memory_pages_of_picked_files(store, config),
        ),
        _refusable("drop_ledger_private_notes", lambda: check_drop_rows(store, config)),
        long("undeclared_vault_data", lambda: check_undeclared_vault_data(config, store)),
        long(
            "contact_record_owner", lambda: check_contact_record_owner(config, store)
        ),
        long("do_not_email_marks", lambda: check_do_not_email_marks(config, store)),
        _refusable("storage_history", lambda: check_storage_history(config, store)),
        _refusable("intake_roots", lambda: check_intake_roots(config, store, resolved_cache_dir)),
        _refusable("multi_target_divergence", lambda: check_multi_target_divergence(config, store)),
        long("raw_values_in_history", lambda: check_raw_values_in_history(config, store)),
        long("attribution_files", lambda: check_attribution_files(config, store)),
        _refusable("queue_values", lambda: check_queue_values(config, store)),
        _refusable("quarantined_journals", lambda: check_quarantined_journals(store)),
        _refusable("deferred_journals", lambda: check_deferred_journals(store)),
        check_wiki_folder(knowledge_dir / "wiki"),
        _refusable("storage_layout", lambda: check_storage_layout(store, resolved_cache_dir)),
        check_access_log(resolved_cache_dir),
        check_access_ledgers(resolved_cache_dir, config),
        check_access_rows_lost(resolved_cache_dir),
    ]


_STATUS_LABEL: dict[Status, str] = {
    "ok": "OK",
    "warn": "WARN",
    "fail": "FAIL",
    "skip": "SKIP",
}


#: Appended (issue athenaeum#2450) only when at least one check is "fail" --
#: a fresh or not-yet-configured install reports FAILs for every setup step
#: not yet done, and nothing before this line said that was expected rather
#: than broken. Points back at the per-FAIL ``fix:`` lines rather than
#: repeating them.
_FRESH_INSTALL_NOTE = (
    "FAILs above are expected on a fresh or not-yet-configured install "
    "until setup is complete -- see the \"fix:\" line under each FAIL for "
    "what to run."
)


def format_report(results: list[CheckResult]) -> str:
    """Human-readable report (issue athenaeum#2298 AC2): every failed check
    prints what is wrong AND the fix.

    When at least one check is ``"fail"``, the report ends with a short
    note (issue athenaeum#2450) saying FAILs are expected on a fresh or
    not-yet-configured install and pointing back at the per-FAIL ``fix:``
    lines above -- never printed when every check is ``"ok"``/``"skip"``,
    and it changes no exit code (that is still :func:`exit_code`'s call).
    """
    lines = ["Athenaeum Doctor", "=" * 40]
    for result in results:
        label = _STATUS_LABEL.get(result.status, result.status.upper())
        lines.append(f"[{label}] {result.name}: {result.detail}")
        if result.status in ("fail", "warn") and result.fix:
            lines.append(f"    fix: {result.fix}")
    failed = [r for r in results if r.status == "fail"]
    lines.append("")
    warned = [r for r in results if r.status == "warn"]
    names = {name for name, _ in _PAGE_CHECKS}
    unmeasured = [
        r for r in results if r.name in names and r.detail.startswith(_UNMEASURED)
    ]
    if failed:
        lines.append(f"{len(failed)} check(s) failed.")
    if unmeasured:
        said = f"{len(unmeasured)} check(s) not measured"
        if warned and not failed:
            said += f", with {len(warned)} warning(s)"
        lines.append(f"{said}.")
    elif failed:
        pass
    elif warned:
        lines.append(f"All checks passed, with {len(warned)} warning(s).")
    else:
        lines.append("All checks passed.")
    earlier = [r for r in results if r.name in names and ", as of " in r.detail]
    if earlier:
        lines[-1] = f"{lines[-1]} {len(earlier)} result(s) are from an earlier measurement."
    if failed:
        lines.append(_FRESH_INSTALL_NOTE)
    return "\n".join(lines)


def exit_code(results: list[CheckResult]) -> int:
    """Non-zero iff at least one check failed (issue athenaeum#2298 AC2) --
    a ``"skip"`` never flips this (AC5)."""
    return 1 if any(r.status == "fail" for r in results) else 0
