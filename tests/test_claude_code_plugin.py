# SPDX-License-Identifier: Apache-2.0
"""Tests for the staged Claude Code plugin tree (issue athenaeum#2368).

One test per acceptance criterion in the issue:

- AC1: every JSON file in the plugin tree parses, and every hook command
  resolves to a script that actually exists, either inside the plugin tree
  or inside ``examples/claude-code/`` (the hooks it reuses, per the issue's
  own "no second copy that can drift" instruction).
- AC2: the manifest's pinned athenaeum version must equal the latest
  RELEASED version (the first dated ``## [X.Y.Z] - <date>`` heading in
  ``CHANGELOG.md``), not ``pyproject.toml``'s per-merge PATCH bump, and must
  stay within ``pyproject.toml``'s MAJOR.MINOR without exceeding it
  (athenaeum#2719; see the plugin README's "Version-bump rule").
- AC3: the launcher, run with ``uv`` genuinely absent from ``PATH`` (a
  from-scratch minimal ``PATH`` directory under ``tmp_path``, never the
  real ``PATH`` -- the real test box always has uv installed), exits 0 and
  names ``uv`` in its output.
- AC4: the launcher's ``--ensure-ready`` hook mode, invoked while a prior
  invocation's prepare lock is already held, returns fast (no real ``uv``
  network call needed -- the lock-held branch returns before touching
  ``uv`` at all) and says it is still preparing.

None of these need network access or a real login; see the module docstring
of ``hooks/launcher.sh`` for why the two bash-only tested paths (AC3, the
"someone else already preparing" half of AC4) need nothing beyond
``env``/``bash`` (and, for AC4, a inert ``uv`` stub that is never actually
executed) on the constructed ``PATH``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from athenaeum.storage.local import STORE_MARKER_CONFIG
from tests.environ_support import child_environ

_REPO = Path(__file__).resolve().parent.parent
_PLUGIN_DIR = _REPO / "examples" / "claude-code-plugin"
_CLAUDE_CODE_DIR = _REPO / "examples" / "claude-code"
_MANIFEST = _PLUGIN_DIR / ".claude-plugin" / "plugin.json"
_MCP_JSON = _PLUGIN_DIR / ".mcp.json"
_HOOKS_JSON = _PLUGIN_DIR / "hooks" / "hooks.json"
_LAUNCHER = _PLUGIN_DIR / "hooks" / "launcher.sh"
_PYPROJECT = _REPO / "pyproject.toml"
_CHANGELOG = _REPO / "CHANGELOG.md"


# ---------------------------------------------------------------------------
# AC1: the staged tree, every JSON file parses, every hook command resolves.
# ---------------------------------------------------------------------------


def test_plugin_tree_has_the_required_files() -> None:
    assert _MANIFEST.is_file(), "no .claude-plugin/plugin.json manifest"
    assert _MCP_JSON.is_file(), "no .mcp.json"
    assert _HOOKS_JSON.is_file(), "no hooks/hooks.json"
    assert _LAUNCHER.is_file(), "no hooks/launcher.sh launcher"


def _all_json_files() -> list[Path]:
    found = sorted(_PLUGIN_DIR.rglob("*.json"))
    assert found, "no *.json found under examples/claude-code-plugin/ -- scan is broken"
    return found


def test_every_json_file_in_the_plugin_tree_parses() -> None:
    for path in _all_json_files():
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            pytest.fail(f"{path.relative_to(_REPO)} is not valid JSON: {exc}")


def _iter_hook_commands(hooks_config: dict) -> list[str]:
    """Flatten every ``command`` string out of a hooks.json-shaped dict,
    tolerating any malformed/missing nesting level (mirrors
    ``athenaeum.doctor._iter_hook_commands``'s own tolerance, reimplemented
    here rather than imported since that function reads a different file
    shape -- ``settings.json``'s top-level ``hooks`` key -- not this
    plugin's own ``hooks/hooks.json``, whose ``hooks`` key sits one level up
    from what ``.claude-plugin/plugin.json`` or ``settings.json`` wrap it
    in)."""
    out: list[str] = []
    hooks = hooks_config.get("hooks")
    if not isinstance(hooks, dict):
        return out
    for entries in hooks.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            inner = entry.get("hooks")
            if not isinstance(inner, list):
                continue
            for hook in inner:
                if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                    out.append(hook["command"])
    return out


def _resolve_command_target(command: str) -> Path | None:
    """First real token of a hook command -- substituting
    ``${CLAUDE_PLUGIN_ROOT}`` with the plugin's own real directory -- same
    shape as ``athenaeum.doctor._resolve_hook_target``, reimplemented
    locally for the same reason as ``_iter_hook_commands`` above."""
    substituted = command.replace("${CLAUDE_PLUGIN_ROOT}", str(_PLUGIN_DIR))
    try:
        tokens = shlex.split(substituted)
    except ValueError:
        tokens = substituted.split()
    for token in tokens:
        if token in ("nohup",):
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
            continue
        if "/" in token:
            return Path(token)
        return None  # a bare command name (sh, bash, ...) -- not a script to resolve
    return None


def test_every_script_a_hook_command_names_exists() -> None:
    """The launcher takes the script to run as an argument, so the arguments
    are checked too, not only the first token."""
    hooks_config = json.loads(_HOOKS_JSON.read_text(encoding="utf-8"))
    named = [
        token
        for command in _iter_hook_commands(hooks_config)
        for token in shlex.split(command.replace("${CLAUDE_PLUGIN_ROOT}", str(_PLUGIN_DIR)))
        if token.endswith(".sh")
    ]
    assert any("session-start-recall.sh" in token for token in named), named
    for token in named:
        assert Path(token).is_file(), token


def test_every_hook_command_points_at_a_real_script_in_scope() -> None:
    hooks_config = json.loads(_HOOKS_JSON.read_text(encoding="utf-8"))
    commands = _iter_hook_commands(hooks_config)
    assert commands, "hooks.json has no hook commands -- scan is broken"
    checked = 0
    for command in commands:
        target = _resolve_command_target(command)
        if target is None:
            continue
        checked += 1
        resolved = target.resolve()
        plugin_root = _PLUGIN_DIR.resolve()
        claude_code_root = _CLAUDE_CODE_DIR.resolve()
        in_plugin_tree = plugin_root in resolved.parents or resolved == plugin_root
        in_claude_code = claude_code_root in resolved.parents
        assert in_plugin_tree or in_claude_code, (
            f"hook command {command!r} resolves to {resolved}, which is "
            "neither inside examples/claude-code-plugin/ nor examples/claude-code/"
        )
        assert resolved.is_file(), (
            f"hook command {command!r} points at {resolved}, which does not exist"
        )
    assert checked > 0, "every hook command token was a bare command name -- test is vacuous"


def test_hooks_json_reuses_the_existing_recall_hooks_not_a_second_copy() -> None:
    """The issue's own instruction: hooks REUSE examples/claude-code/'s
    scripts. This fails if a future edit copies one of them into the
    plugin tree instead of referencing the original."""
    hooks_config = json.loads(_HOOKS_JSON.read_text(encoding="utf-8"))
    commands = " ".join(_iter_hook_commands(hooks_config))
    for shared_script in (
        "session-start-recall.sh",
        "user-prompt-recall.sh",
        "wiki-context-inject.sh",
        "pre-compact-save.sh",
    ):
        if shared_script in commands:
            assert not (_PLUGIN_DIR / "hooks" / shared_script).exists(), (
                f"{shared_script} is referenced AND duplicated under the plugin's "
                "own hooks/ directory -- two copies that can drift"
            )


# ---------------------------------------------------------------------------
# AC2: the manifest's pinned version must track the latest RELEASE.
#
# pyproject.toml's PATCH digit moves on every merge to develop, but only a
# release tag publishes to PyPI, so the pin tracks the latest released
# version recorded in CHANGELOG.md (athenaeum#2719). A looser guard against
# pyproject.toml (same MAJOR.MINOR, never ahead of it) still catches a pin
# that drifts far, e.g. a MINOR bump made without a CHANGELOG cut.
# ---------------------------------------------------------------------------

_BUMP_RULE_HINT = "see examples/claude-code-plugin/README.md, 'Version-bump rule'"
_RELEASE_HEADING = re.compile(r"^## \[(\d+\.\d+\.\d+)\] - \S+", re.MULTILINE)


def _pyproject_version() -> str:
    text = _PYPROJECT.read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert match, "could not find [project].version in pyproject.toml -- scan is broken"
    return match.group(1)


def _latest_released_version(changelog_text: str) -> str | None:
    """The version of the first dated ``## [X.Y.Z] - <date>`` heading.

    ``## [Unreleased]`` never matches (it is neither a version nor dated),
    so it is skipped without special-casing. Returns ``None`` when the
    changelog records no release at all."""
    match = _RELEASE_HEADING.search(changelog_text)
    return match.group(1) if match else None


def _version_tuple(version: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version)
    assert match, f"{version!r} is not a plain MAJOR.MINOR.PATCH version"
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def _pin_violation(pinned: str, released: str, pyproject: str) -> str | None:
    """Why ``pinned`` is wrong, or ``None`` when it is acceptable."""
    if pinned != released:
        return (
            f"plugin.json pins athenaeum=={pinned} but the latest released version in "
            f"CHANGELOG.md is {released} -- the pin tracks the latest release, so bump "
            f"the manifest's 'version' at the release cut ({_BUMP_RULE_HINT})"
        )
    pin_v, py_v = _version_tuple(pinned), _version_tuple(pyproject)
    if pin_v[:2] != py_v[:2]:
        return (
            f"plugin.json pins athenaeum=={pinned} but pyproject.toml's [project].version "
            f"is {pyproject} -- MAJOR.MINOR differ, so the pin has drifted from the "
            f"version line being developed ({_BUMP_RULE_HINT})"
        )
    if pin_v > py_v:
        return (
            f"plugin.json pins athenaeum=={pinned}, which is ahead of pyproject.toml's "
            f"[project].version {pyproject} -- the pin must name an already-released "
            f"version ({_BUMP_RULE_HINT})"
        )
    return None


def test_manifest_pins_exactly_one_athenaeum_version() -> None:
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    assert isinstance(manifest.get("version"), str) and manifest["version"], (
        "plugin.json has no top-level 'version' string -- nothing is pinned"
    )


def test_manifest_version_pin_matches_latest_release() -> None:
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    released = _latest_released_version(_CHANGELOG.read_text(encoding="utf-8"))
    assert released, "no dated '## [X.Y.Z] - <date>' heading in CHANGELOG.md -- scan is broken"
    violation = _pin_violation(manifest["version"], released, _pyproject_version())
    assert violation is None, violation


_CHANGELOG_SAMPLE = """# Changelog

## [Unreleased]

### Fixed

- Something (athenaeum#1).

## [0.25.0] - 2026-11-16

## [0.24.0] - 2026-11-15
"""


def test_latest_released_version_skips_unreleased_and_takes_first_dated_heading() -> None:
    assert _latest_released_version(_CHANGELOG_SAMPLE) == "0.25.0"


def test_latest_released_version_ignores_undated_version_headings() -> None:
    text = "## [Unreleased]\n\n## [0.26.0]\n\n## [0.25.0] - 2026-11-16\n"
    assert _latest_released_version(text) == "0.25.0"


def test_latest_released_version_is_none_without_any_release() -> None:
    assert _latest_released_version("# Changelog\n\n## [Unreleased]\n") is None


def test_pin_passes_when_pyproject_is_a_patch_ahead_of_the_release() -> None:
    assert _pin_violation("0.25.0", "0.25.0", "0.25.1") is None
    assert _pin_violation("0.25.0", "0.25.0", "0.25.0") is None


def test_pin_fails_when_it_differs_from_the_latest_release() -> None:
    for pinned in ("0.24.0", "0.25.1"):
        violation = _pin_violation(pinned, "0.25.0", "0.25.3")
        assert violation is not None
        assert "latest released version" in violation
        assert "Version-bump rule" in violation


def test_pin_fails_when_major_minor_differs_from_pyproject() -> None:
    for pyproject in ("0.26.0", "1.25.0"):
        violation = _pin_violation("0.25.0", "0.25.0", pyproject)
        assert violation is not None
        assert "MAJOR.MINOR" in violation
        assert "Version-bump rule" in violation


def test_pin_fails_when_ahead_of_pyproject() -> None:
    violation = _pin_violation("0.25.2", "0.25.2", "0.25.1")
    assert violation is not None
    assert "ahead of" in violation
    assert "Version-bump rule" in violation


def test_launcher_derives_the_same_pin_from_the_manifest() -> None:
    """Guards against a second, independently-drifting copy of the pin
    living inside launcher.sh itself -- the script parses it out of
    plugin.json at runtime rather than hardcoding it a second time."""
    script_text = _LAUNCHER.read_text(encoding="utf-8")
    assert '"version"' in script_text, (
        "launcher.sh no longer reads the 'version' key out of plugin.json -- "
        "check it has not grown a second hardcoded version literal instead"
    )
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    assert manifest["version"] not in (
        "0.0.0",
        "",
    ), "manifest version pin looks like a placeholder"


# ---------------------------------------------------------------------------
# AC3: uv genuinely absent -> exit 0, visible message naming uv.
# ---------------------------------------------------------------------------


def _minimal_path_dir(tmp_path: Path, *, with_uv: bool) -> Path:
    """A from-scratch PATH directory -- never the real ``PATH``, so this is
    true regardless of whether the box running CI happens to have uv
    installed.

    ``with_uv=False`` (AC3) builds a PATH containing ONLY ``env`` and
    ``bash`` -- the uv-absent branch returns before touching the
    filesystem, so nothing else is needed, and the absence of anything
    else is itself part of what proves that branch never shells out.
    ``with_uv=True`` additionally carries the small set of external
    commands the lock-liveness/reclaim paths use (``mkdir``, ``rm``,
    ``date``, ``cat``, ``kill``, ``nohup``) plus an inert ``uv`` stub --
    every caller of ``with_uv=True`` exercises at least one of those
    paths (issue athenaeum#2368 follow-up, PR athenaeum#2575 review)."""
    bin_dir = tmp_path / "minimal-bin"
    bin_dir.mkdir()
    tools = ("env", "bash")
    if with_uv:
        tools += ("mkdir", "rm", "date", "cat", "kill", "nohup")
    for tool in tools:
        real = shutil.which(tool)
        assert real, f"{tool} is not on the real PATH -- cannot build the test fixture"
        (bin_dir / tool).symlink_to(real)
    if with_uv:
        uv_stub = bin_dir / "uv"
        uv_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        uv_stub.chmod(0o755)
    return bin_dir


def _run_launcher(
    *args: str,
    tmp_path: Path,
    path_dir: Path,
    cache_dir: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": str(path_dir), "CLAUDE_PLUGIN_ROOT": str(_PLUGIN_DIR)}
    if cache_dir is not None:
        env["ATHENAEUM_CACHE_DIR"] = str(cache_dir)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(_LAUNCHER), *args],
        env=child_environ(env),
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_launcher_with_uv_absent_exits_zero_and_names_uv(tmp_path: Path) -> None:
    bin_dir = _minimal_path_dir(tmp_path, with_uv=False)
    result = _run_launcher("--ensure-ready", tmp_path=tmp_path, path_dir=bin_dir)
    assert result.returncode == 0, (
        f"a missing uv must not kill the session: stdout={result.stdout!r} "
        f"stderr={result.stderr!r}"
    )
    combined = result.stdout + result.stderr
    assert "uv" in combined, f"message does not name uv: {combined!r}"
    assert combined.strip(), "a missing uv must not be a silently dead hook"


def test_launcher_passthrough_mode_also_handles_uv_absent(tmp_path: Path) -> None:
    """Same counter-example, but through the .mcp.json-shaped passthrough
    invocation (no --ensure-ready) -- the uv check runs before any
    mode-specific branch, so both callers get the same protection."""
    bin_dir = _minimal_path_dir(tmp_path, with_uv=False)
    result = _run_launcher("serve", tmp_path=tmp_path, path_dir=bin_dir)
    assert result.returncode == 0
    assert "uv" in (result.stdout + result.stderr)


# ---------------------------------------------------------------------------
# AC4: first run, dependency build pending -> hook returns fast, says so.
# ---------------------------------------------------------------------------


def _seed_live_lock(lock_dir: Path) -> subprocess.Popen[bytes]:
    """Create ``lock_dir`` with a genuinely-running PID and a fresh
    ``started-at`` timestamp -- what a real in-progress ``--prepare``
    worker's lock looks like. The caller must terminate the returned
    process."""
    lock_dir.mkdir(parents=True)
    proc = subprocess.Popen(["sleep", "30"])
    (lock_dir / "pid").write_text(str(proc.pid), encoding="utf-8")
    (lock_dir / "started-at").write_text(str(int(time.time())), encoding="utf-8")
    return proc


def _seed_dead_lock(lock_dir: Path, *, started_at: int | None = None) -> None:
    """Create ``lock_dir`` with a PID that is GENUINELY no longer running
    (a short-lived subprocess, waited-on so it is fully reaped) plus a
    ``started-at`` timestamp -- simulating a ``--prepare`` worker killed
    before reaching its own ``rm -rf "$LOCK_DIR"`` cleanup (issue
    athenaeum#2368 follow-up, PR athenaeum#2575 review)."""
    lock_dir.mkdir(parents=True)
    dead = subprocess.Popen(["true"])
    dead.wait()
    (lock_dir / "pid").write_text(str(dead.pid), encoding="utf-8")
    recorded_start = int(time.time()) if started_at is None else started_at
    (lock_dir / "started-at").write_text(str(recorded_start), encoding="utf-8")


def test_ensure_ready_returns_fast_and_reports_preparing_while_a_build_is_pending(
    tmp_path: Path,
) -> None:
    bin_dir = _minimal_path_dir(tmp_path, with_uv=True)
    cache_dir = tmp_path / "cache"
    lock_dir = cache_dir / "claude-code-plugin" / "prepare.lock"
    live_proc = _seed_live_lock(lock_dir)
    try:
        started = time.monotonic()
        result = _run_launcher(
            "--ensure-ready", tmp_path=tmp_path, path_dir=bin_dir, cache_dir=cache_dir
        )
        elapsed = time.monotonic() - started

        assert result.returncode == 0
        assert elapsed < 2.0, (
            f"a pending first-run build must not block the hook: took {elapsed:.2f}s"
        )
        combined = result.stdout + result.stderr
        assert "preparing" in combined.lower(), (
            f"no 'still preparing' message while a build is pending: {combined!r}"
        )
        # The lock this test seeded must be left alone -- this invocation
        # did not win the race to prepare a LIVE worker, so it must not
        # touch the lock at all.
        assert lock_dir.is_dir(), "the pending-build lock was removed by a non-owning invocation"
    finally:
        live_proc.terminate()
        live_proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# PR athenaeum#2575 review: a lock whose owning worker died without ever
# reaching its own cleanup must self-heal, not wedge every future session
# in "still preparing" forever.
# ---------------------------------------------------------------------------


def test_ensure_ready_recovers_from_a_dead_prepare_worker(tmp_path: Path) -> None:
    bin_dir = _minimal_path_dir(tmp_path, with_uv=True)
    cache_dir = tmp_path / "cache"
    lock_dir = cache_dir / "claude-code-plugin" / "prepare.lock"
    _seed_dead_lock(lock_dir)
    old_pid = (lock_dir / "pid").read_text(encoding="utf-8").strip()

    started = time.monotonic()
    result = _run_launcher(
        "--ensure-ready", tmp_path=tmp_path, path_dir=bin_dir, cache_dir=cache_dir
    )
    elapsed = time.monotonic() - started

    assert result.returncode == 0
    assert elapsed < 2.0, f"recovering from a dead lock must not block the hook: {elapsed:.2f}s"
    combined = result.stdout + result.stderr
    assert "prepare" in combined.lower()
    # Must be told apart from the plain "someone else is live" message --
    # an operator reading the log should see this was a recovery, not a
    # normal pending state.
    assert "restarting" in combined.lower() or "previous attempt" in combined.lower(), (
        f"no distinct recovery message for a dead-worker lock: {combined!r}"
    )

    # The reclaim must actually have happened: a NEW worker (new pid) now
    # owns the lock, not the dead one this test seeded.
    assert lock_dir.is_dir()
    new_pid = (lock_dir / "pid").read_text(encoding="utf-8").strip()
    assert new_pid != old_pid, "the dead lock's pid was never replaced -- no worker was relaunched"

    # The relaunched worker must actually run to completion against the
    # inert uv stub (proof this isn't just message text with no real
    # recovery behind it), well inside this test's own timeout.
    prepare_log = cache_dir / "claude-code-plugin" / "prepare.log"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if prepare_log.is_file() and "prepare: ready" in prepare_log.read_text(encoding="utf-8"):
            break
        time.sleep(0.1)
    else:
        log_text = prepare_log.read_text(encoding="utf-8") if prepare_log.is_file() else "<missing>"
        pytest.fail(f"relaunched prepare worker never finished; log={log_text}")


def test_ensure_ready_does_not_reclaim_a_genuinely_live_lock(tmp_path: Path) -> None:
    """The regression guard for the fix above: staleness detection must not
    be so eager that it stampedes a concurrent, genuinely-still-running
    prepare worker."""
    bin_dir = _minimal_path_dir(tmp_path, with_uv=True)
    cache_dir = tmp_path / "cache"
    lock_dir = cache_dir / "claude-code-plugin" / "prepare.lock"
    live_proc = _seed_live_lock(lock_dir)
    live_pid = str(live_proc.pid)
    try:
        result = _run_launcher(
            "--ensure-ready", tmp_path=tmp_path, path_dir=bin_dir, cache_dir=cache_dir
        )
        assert result.returncode == 0
        combined = result.stdout + result.stderr
        assert "restarting" not in combined.lower()
        assert "previous attempt" not in combined.lower()
        assert (lock_dir / "pid").read_text(encoding="utf-8").strip() == live_pid, (
            "a genuinely live lock's pid was overwritten -- it was wrongly reclaimed"
        )
        prepare_log = cache_dir / "claude-code-plugin" / "prepare.log"
        assert not prepare_log.exists(), (
            "a second prepare worker was started against a genuinely live lock"
        )
    finally:
        live_proc.terminate()
        live_proc.wait(timeout=5)


def test_ensure_ready_reports_ready_once_the_marker_exists(tmp_path: Path) -> None:
    bin_dir = _minimal_path_dir(tmp_path, with_uv=True)
    cache_dir = tmp_path / "cache"
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    marker = cache_dir / "claude-code-plugin" / f"ready-mcp-{manifest['version']}"
    marker.parent.mkdir(parents=True)
    marker.touch()

    result = _run_launcher(
        "--ensure-ready", tmp_path=tmp_path, path_dir=bin_dir, cache_dir=cache_dir
    )
    assert result.returncode == 0
    combined = (result.stdout + result.stderr).lower()
    assert "ready" in combined
    assert "preparing" not in combined


# ---------------------------------------------------------------------------
# athenaeum#3046: a clean machine must reach a running MCP server. Stubbed
# `uv` and `claude` on a from-scratch PATH -- no network, no login.
# ---------------------------------------------------------------------------


def _stubbed_path_dir(tmp_path: Path) -> tuple[Path, Path]:
    """A PATH with a recording ``uv`` stub and a recording ``claude`` stub.

    The ``uv`` stub appends its argv (one line per call) to ``calls.log`` and,
    when it sees ``athenaeum init --path <dir>``, creates ``<dir>`` the way
    the real ``init`` would. Returns ``(bin_dir, calls_log)``."""
    bin_dir = _minimal_path_dir(tmp_path, with_uv=True)
    log = tmp_path / "calls.log"
    (bin_dir / "uv").unlink()
    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        "#!/bin/sh\n"
        f'echo "uv $*" >> "{log}"\n'
        'prev=""\n'
        'init=0\n'
        'for a in "$@"; do\n'
        '  [ "$a" = "init" ] && init=1\n'
        '  if [ "$init" = 1 ] && [ "$prev" = "--path" ]; then mkdir -p "$a"; fi\n'
        '  prev="$a"\n'
        "done\n"
        "exit 0\n",
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)
    claude_stub = bin_dir / "claude"
    claude_stub.write_text(f'#!/bin/sh\necho "claude $*" >> "{log}"\nexit 0\n', encoding="utf-8")
    claude_stub.chmod(0o755)
    return bin_dir, log


def _serve(
    tmp_path: Path, *serve_args: str
) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    bin_dir, log = _stubbed_path_dir(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    result = _run_launcher(
        "serve",
        *serve_args,
        tmp_path=tmp_path,
        path_dir=bin_dir,
        cache_dir=tmp_path / "cache",
        extra_env={"HOME": str(home)},
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls, home


def test_pinned_spec_carries_the_mcp_extra_at_the_manifest_version(tmp_path: Path) -> None:
    """The pin is derived from the manifest (never hardcoded here), so this
    stays true across releases; the separate pin-vs-release tests own whether
    the manifest itself names the current release."""
    version = json.loads(_MANIFEST.read_text(encoding="utf-8"))["version"]
    result, calls, _ = _serve(tmp_path, "--path", str(tmp_path / "kb"))
    assert result.returncode == 0, result.stderr
    assert calls, "the launcher never invoked uv"
    assert all(f"athenaeum[mcp]=={version}" in c for c in calls), calls
    assert not any("--with athenaeum==" in c for c in calls), calls


def test_prepare_warm_up_also_uses_the_mcp_extra(tmp_path: Path) -> None:
    bin_dir, log = _stubbed_path_dir(tmp_path)
    version = json.loads(_MANIFEST.read_text(encoding="utf-8"))["version"]
    result = _run_launcher(
        "--prepare",
        tmp_path=tmp_path,
        path_dir=bin_dir,
        cache_dir=tmp_path / "cache",
        extra_env={"HOME": str(tmp_path)},
    )
    assert result.returncode == 0
    assert f"athenaeum[mcp]=={version}" in log.read_text(encoding="utf-8")


def test_serve_creates_a_missing_knowledge_directory_via_init(tmp_path: Path) -> None:
    kb = tmp_path / "does" / "not" / "exist"
    result, calls, _ = _serve(tmp_path, "--path", str(kb))
    assert result.returncode == 0, result.stderr
    assert kb.is_dir(), "the launcher did not create the knowledge directory"
    init_idx = next(i for i, c in enumerate(calls) if " athenaeum init --path " in c)
    serve_idx = next(i for i, c in enumerate(calls) if " athenaeum serve" in c)
    assert init_idx < serve_idx, "init must run before serve"
    assert f"init --path {kb}" in calls[init_idx]
    # stdout is the MCP protocol channel -- init chatter must not land there.
    assert "init" not in result.stdout
    assert not any(c.startswith("claude") for c in calls)


def test_serve_does_not_reinit_an_existing_knowledge_directory(tmp_path: Path) -> None:
    kb = tmp_path / "kb"
    (kb / "wiki" / "_schema").mkdir(parents=True)
    result, calls, _ = _serve(tmp_path, "--path", str(kb))
    assert result.returncode == 0
    assert not any(" athenaeum init" in c for c in calls), calls


def test_serve_default_path_is_home_knowledge_when_unconfigured(tmp_path: Path) -> None:
    """An empty or unsubstituted ``${user_config.*}`` value falls back to the
    default, and the leading ``~`` is expanded against ``$HOME``."""
    for i, raw in enumerate(("", "${user_config.knowledgePath}")):
        sub = tmp_path / f"run{i}"
        sub.mkdir()
        result, calls, home = _serve(sub, "--path", raw)
        assert result.returncode == 0, result.stderr
        assert (home / "knowledge").is_dir()
        assert any(f"init --path {home}/knowledge" in c for c in calls), calls
        # serve must be handed the SAME resolved path, never the raw token/empty.
        serve = next(c for c in calls if " athenaeum serve" in c)
        assert serve.endswith(f"serve --path {home}/knowledge"), serve


def test_serve_expands_a_tilde_in_a_configured_path(tmp_path: Path) -> None:
    result, calls, home = _serve(tmp_path, "--path", "~/my-kb")
    assert result.returncode == 0
    assert (home / "my-kb").is_dir()
    assert any(c.endswith(f"serve --path {home}/my-kb") for c in calls), calls


def test_serve_without_a_path_gets_the_default_appended(tmp_path: Path) -> None:
    result, calls, home = _serve(tmp_path)
    assert result.returncode == 0
    assert (home / "knowledge").is_dir()
    assert any(c.endswith(f"serve --path {home}/knowledge") for c in calls), calls


def test_serve_equals_form_path_is_rewritten_too(tmp_path: Path) -> None:
    result, calls, _ = _serve(tmp_path, "--path=" + str(tmp_path / "eq"))
    assert result.returncode == 0
    assert (tmp_path / "eq").is_dir()
    assert any(c.endswith(f"serve --path={tmp_path / 'eq'}") for c in calls), calls


def test_mcp_json_passes_user_config_knowledge_path_to_serve() -> None:
    server = json.loads(_MCP_JSON.read_text(encoding="utf-8"))["mcpServers"]["athenaeum"]
    args = server["args"]
    assert args[0] == "serve"
    assert args[args.index("--path") + 1] == "${user_config.knowledgePath}"
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    assert "knowledgePath" in manifest["userConfig"]
    assert manifest["userConfig"]["knowledgePath"]["default"] == "~/knowledge"


def test_knowledge_path_option_names_its_default_and_says_it_is_optional() -> None:
    # Claude Code's configure output shows the option title and install says
    # "not yet set"; the title carries the default and the description opens
    # with the optional/default statement (athenaeum#3098).
    option = json.loads(_MANIFEST.read_text(encoding="utf-8"))["userConfig"]["knowledgePath"]
    assert "~/knowledge" in option["title"]
    assert "default" in option["title"].lower()
    assert option["description"].startswith("Optional: leave unset to use ~/knowledge.")
    assert option["default"] == "~/knowledge"


def test_uv_missing_message_reaches_the_session_through_hook_stdout(tmp_path: Path) -> None:
    bin_dir = _minimal_path_dir(tmp_path, with_uv=False)
    result = _run_launcher("--ensure-ready", tmp_path=tmp_path, path_dir=bin_dir)
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert "uv" in payload["systemMessage"]  # shown to the user
    context = payload["hookSpecificOutput"]["additionalContext"]  # shown to the model
    assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "install" in context.lower() and "uv" in context
    # The cached-failure wait and the retry-now path are named (athenaeum#3097).
    for text in (payload["systemMessage"], context):
        assert "15 minutes" in text
        assert "edit the plugin config" in text
        assert "claude plugin configure athenaeum@athenaeum-claude-plugin" in text
    # MCP passthrough keeps stdout clean (protocol channel) and uses stderr.
    mcp = _run_launcher("serve", tmp_path=tmp_path, path_dir=bin_dir)
    assert mcp.stdout == ""
    assert "uv" in mcp.stderr


def test_the_warm_up_hook_does_not_discard_its_output() -> None:
    hooks = json.loads(_HOOKS_JSON.read_text(encoding="utf-8"))
    commands = _iter_hook_commands(hooks)
    warm = [c for c in commands if "--ensure-ready" in c]
    assert len(warm) == 1
    assert "2>/dev/null" not in warm[0] and "/dev/null" not in warm[0]
    assert warm[0].rstrip().endswith("|| true"), "the warm-up must never block the session"


# ---------------------------------------------------------------------------
# athenaeum#3768: the decision-queue SessionStart entry runs
# `athenaeum-claude-hook` from the pinned release, never from a bare PATH
# lookup a uv-only plugin install does not populate.
# ---------------------------------------------------------------------------


def _first_token(command: str) -> str:
    try:
        return shlex.split(command)[0]
    except (ValueError, IndexError):
        return command.split()[0] if command.split() else ""


def test_no_hook_command_runs_athenaeum_claude_hook_from_path() -> None:
    hooks = json.loads(_HOOKS_JSON.read_text(encoding="utf-8"))
    commands = _iter_hook_commands(hooks)
    for command in commands:
        assert _first_token(command) != "athenaeum-claude-hook", (
            f"{command!r} looks athenaeum-claude-hook up on PATH, which a "
            "uv-materialised plugin install does not have"
        )
    queue = [c for c in commands if "--session-start-hook" in c]
    assert len(queue) == 1, commands
    assert _first_token(queue[0]) == "${CLAUDE_PLUGIN_ROOT}/hooks/launcher.sh"
    assert queue[0].rstrip().endswith("|| true"), "the hook must never block the session"


def test_session_start_hook_runs_the_packaged_hook_from_the_pinned_release(
    tmp_path: Path,
) -> None:
    bin_dir, log = _stubbed_path_dir(tmp_path)
    for tool in ("sed", "head", "tail"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    (tmp_path / "knowledge" / "wiki" / "_schema").mkdir(parents=True)
    cache_dir = tmp_path / "cache"
    version = json.loads(_MANIFEST.read_text(encoding="utf-8"))["version"]
    marker = cache_dir / "claude-code-plugin" / f"ready-mcp-{version}"
    marker.parent.mkdir(parents=True)
    marker.touch()

    result = _run_launcher(
        "--session-start-hook",
        tmp_path=tmp_path,
        path_dir=bin_dir,
        cache_dir=cache_dir,
        extra_env={"HOME": str(tmp_path)},
    )
    assert result.returncode == 0, result.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1, calls
    assert f"--with athenaeum[mcp]=={version} " in calls[0], calls
    assert calls[0].endswith(" athenaeum-claude-hook --session-start"), calls


def test_session_start_hook_is_silent_and_skips_uv_before_the_release_is_ready(
    tmp_path: Path,
) -> None:
    bin_dir, log = _stubbed_path_dir(tmp_path)
    started = time.monotonic()
    result = _run_launcher(
        "--session-start-hook",
        tmp_path=tmp_path,
        path_dir=bin_dir,
        cache_dir=tmp_path / "cache",
        extra_env={"HOME": str(tmp_path)},
    )
    assert time.monotonic() - started < 5
    assert result.returncode == 0
    assert result.stdout == ""
    assert not log.exists(), "a cold build must never run inside this 5-second hook"


def test_session_start_hook_with_uv_absent_exits_zero_silently(tmp_path: Path) -> None:
    """The warm-up entry already shows the uv message; this one stays quiet."""
    bin_dir = _minimal_path_dir(tmp_path, with_uv=False)
    result = _run_launcher("--session-start-hook", tmp_path=tmp_path, path_dir=bin_dir)
    assert result.returncode == 0
    assert result.stdout == ""


# ---------------------------------------------------------------------------
# athenaeum#4372: the folder Claude Code is opened in must not change what
# `uv` runs, and nothing may be written there.
# ---------------------------------------------------------------------------


#: ``uv run`` at a command position (so the word in a message does not count),
#: with any global options between the two words.
_UV_RUN = re.compile(r"(?:^|[;&|(]|\bexec|\bif|\bthen)\s*uv(?:\s+-\S+)*\s+run\b")


def _uv_run_lines(script: str) -> list[str]:
    """Every non-comment logical line of *script* that invokes ``uv run``."""
    logical = script.replace("\\\n", " ").splitlines()
    return [
        line.strip()
        for line in logical
        if not line.strip().startswith("#") and _UV_RUN.search(line)
    ]


def _unguarded_uv_runs(script: str) -> list[str]:
    return [
        line
        for line in _uv_run_lines(script)
        if not all(flag in line for flag in ("--no-project", "--isolated", "--directory /"))
    ]


def test_every_uv_run_in_the_launcher_ignores_the_current_folder() -> None:
    script = _LAUNCHER.read_text(encoding="utf-8")
    assert _uv_run_lines(script), "found no `uv run` in the launcher -- scan is broken"
    assert not _unguarded_uv_runs(script)


def test_a_uv_run_without_the_options_is_detected() -> None:
    script = _LAUNCHER.read_text(encoding="utf-8")
    for added in (
        'uv run --python 3.13 --with "$PINNED_SPEC" athenaeum status',
        "uv run --no-project athenaeum status",
        "uv run --no-project --directory / athenaeum status",
        "uv --quiet run athenaeum status",
    ):
        assert _unguarded_uv_runs(f"{script}\n{added}\n") == [added]


def _write_stand_in_release(wheel_dir: Path, version: str) -> None:
    """A wheel named ``athenaeum`` at the pinned *version* that only reports
    what it can see, so a real ``uv`` can resolve the launcher's pin offline."""
    module = (
        "import importlib.util, json, os, sys\n"
        "def main():\n"
        "    print(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(),\n"
        "                      'leak': importlib.util.find_spec('leakprobe') is not None}))\n"
    )
    info = f"athenaeum-{version}.dist-info"
    files = {
        "stand_in_release.py": module,
        f"{info}/METADATA": (
            f"Metadata-Version: 2.1\nName: athenaeum\nVersion: {version}\nProvides-Extra: mcp\n"
        ),
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{info}/entry_points.txt": "[console_scripts]\nathenaeum = stand_in_release:main\n",
    }
    record = "".join(f"{name},,\n" for name in [*files, f"{info}/RECORD"])
    wheel_dir.mkdir()
    with zipfile.ZipFile(wheel_dir / f"athenaeum-{version}-py3-none-any.whl", "w") as whl:
        for name, text in {**files, f"{info}/RECORD": record}.items():
            whl.writestr(name, text)


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


_PROJECTS = {
    "excludes-3.13": {
        "pyproject.toml": (
            '[project]\nname = "theirs"\nversion = "1"\nrequires-python = ">=3.10,<3.13"\n'
        )
    },
    "compatible": {"pyproject.toml": '[project]\nname = "theirs"\nversion = "1"\n'},
    "broken-pyproject": {"pyproject.toml": "this is [ not toml\n"},
    "own-uv-settings": {
        "uv.toml": 'index-url = "http://127.0.0.1:9/simple"\nno-index = false\n',
        ".python-version": "3.10\n",
    },
}


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs a real uv")
def test_real_uv_does_not_take_an_athenaeum_from_the_python_on_path(tmp_path: Path) -> None:
    """A Python that has its own `athenaeum` of the pinned version, with other
    packages beside it: without `--isolated`, uv runs in it and builds nothing."""
    version = json.loads(_MANIFEST.read_text(encoding="utf-8"))["version"]
    _write_stand_in_release(tmp_path / "wheels", version)
    home = tmp_path / "home"
    (home / ".config" / "uv").mkdir(parents=True)
    (home / ".config" / "uv" / "uv.toml").write_text(
        f'no-index = true\nfind-links = ["{tmp_path / "wheels"}"]\n', encoding="utf-8"
    )
    uv = shutil.which("uv")
    system = tmp_path / "system"
    subprocess.run(
        [uv, "venv", "--quiet", "--python", sys.executable, str(system)], check=True, cwd=tmp_path
    )
    site = next(system.glob("lib/python*/site-packages"))
    (site / "leakprobe.py").write_text("X = 1\n", encoding="utf-8")
    (site / "stand_in_release.py").write_text(
        "def main():\n    print('the athenaeum of the interpreter')\n", encoding="utf-8"
    )
    info = site / f"athenaeum-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: athenaeum\nVersion: {version}\nProvides-Extra: mcp\n",
        encoding="utf-8",
    )
    (info / "RECORD").write_text("", encoding="utf-8")
    _script(
        system / "bin" / "athenaeum",
        f'exec "{system / "bin" / "python"}" -c '
        "'from stand_in_release import main; main()'\n",
    )

    result = subprocess.run(
        [str(_LAUNCHER), "status"],
        env=child_environ({
            "PATH": f"{system / 'bin'}:{Path(uv).parent}:/usr/bin:/bin",
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
            "UV_PYTHON_DOWNLOADS": "never",
            "UV_PYTHON_PREFERENCE": "only-system",
            "CLAUDE_PLUGIN_ROOT": str(_PLUGIN_DIR),
            "ATHENAEUM_CACHE_DIR": str(tmp_path / "cache"),
        }),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("{"), result.stdout
    assert not json.loads(result.stdout)["leak"], "the interpreter's packages reached the release"


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs a real uv")
@pytest.mark.parametrize("project", sorted(_PROJECTS))
def test_real_uv_ignores_the_current_folder(tmp_path: Path, project: str) -> None:
    """Real ``uv``, no network: the user's own uv settings point it at a
    stand-in wheel, which proves those settings still apply."""
    version = json.loads(_MANIFEST.read_text(encoding="utf-8"))["version"]
    _write_stand_in_release(tmp_path / "wheels", version)
    home = tmp_path / "home"
    (home / ".config" / "uv").mkdir(parents=True)
    (home / ".config" / "uv" / "uv.toml").write_text(
        f'no-index = true\nfind-links = ["{tmp_path / "wheels"}"]\n', encoding="utf-8"
    )
    folder = tmp_path / "project"
    folder.mkdir()
    for name, text in _PROJECTS[project].items():
        (folder / name).write_text(text, encoding="utf-8")
    venv = folder / ".venv"
    subprocess.run(
        [shutil.which("uv"), "venv", "--quiet", "--python", sys.executable, str(venv)],
        check=True,
        cwd=tmp_path,
    )
    site = next(venv.glob("lib/python*/site-packages"))
    (site / "leakprobe.py").write_text("X = 1\n", encoding="utf-8")
    before = _tree(folder)

    env = {
        "PATH": f"{Path(shutil.which('uv')).parent}:{Path(sys.executable).parent}:/usr/bin:/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "UV_PYTHON_DOWNLOADS": "never",
        "VIRTUAL_ENV": str(venv),
        "CLAUDE_PLUGIN_ROOT": str(_PLUGIN_DIR),
        "ATHENAEUM_CACHE_DIR": str(tmp_path / "cache"),
    }
    result = subprocess.run(
        [str(_LAUNCHER), "status"],
        env=child_environ(env),
        cwd=folder,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)
    assert seen["argv"] == ["status"]
    assert Path(seen["cwd"]).resolve() == folder.resolve()
    assert not seen["leak"], "the folder's virtual environment reached the release"
    assert _tree(folder) == before


# ---------------------------------------------------------------------------
# athenaeum#4371: with only the plugin installed, every command in hooks.json
# works with nothing but `uv`, and athenaeum comes from the pinned release.
#
# The `uv` here is a stand-in that checks how it is called and then runs the
# command with this checkout as "the pinned release". `python3`, `athenaeum`
# and `athenaeum-claude-hook` outside it are decoys that fail and record it.
# ---------------------------------------------------------------------------

_HOOK_TOOLS = (
    "awk", "basename", "bash", "cat", "chmod", "cksum", "cut", "date", "env", "find", "grep",
    "head", "kill", "ls", "mkdir", "mktemp", "mv", "nohup", "rm", "sed", "sh", "sleep",
    "sort", "stat", "tail", "tr", "xargs",
)
_PAGE_NAME = "Larkfen Chess Society"


def _script(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
    path.chmod(0o755)


class _PluginOnly:
    """A home where the plugin is installed and athenaeum is not."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        flat: bool = False,
        ready: bool = True,
        cache_setting: str | None = "~/.cache/athenaeum",
    ) -> None:
        """*cache_setting* is ATHENAEUM_CACHE_DIR, ``None`` to leave it unset."""
        self.home = tmp_path / "home"
        self.log = tmp_path / "uv.log"
        self.outside = tmp_path / "outside.log"
        self.default_cache = self.home / ".cache" / "athenaeum"
        self.cache = self.default_cache
        self.env: dict[str, str] = {}
        if cache_setting is not None:
            self.cache = self.home / cache_setting.removeprefix("~/")
            # The plain case stays absolute, as the other tests always had it.
            self.env["ATHENAEUM_CACHE_DIR"] = (
                str(self.cache) if self.cache == self.default_cache else cache_setting
            )
        self.cwd = self.home
        self.plugin = tmp_path / "install" / "claude-code-plugin"
        shutil.copytree(_PLUGIN_DIR, self.plugin)
        hooks = self.plugin / "hooks" / "hooks.json"
        scripts = tmp_path / "install" / "claude-code"
        shutil.copytree(_CLAUDE_CODE_DIR, scripts)
        if flat:  # the published repository: the scripts sit beside the launcher
            for script in scripts.glob("*.sh"):
                shutil.copy(script, self.plugin / "hooks")
            shutil.rmtree(scripts)
            hooks.write_text(
                hooks.read_text(encoding="utf-8").replace("/../claude-code/", "/hooks/"),
                encoding="utf-8",
            )
        self.config = json.loads(hooks.read_text(encoding="utf-8"))["hooks"]

        release = tmp_path / "release"
        self.bin = tmp_path / "bin"
        release.mkdir()
        self.bin.mkdir()
        python = f'PYTHONPATH="{_REPO / "src"}" exec "{sys.executable}"'
        _script(release / "python", f'{python} "$@"\n')
        _script(release / "athenaeum", f'{python} -m athenaeum "$@"\n')
        _script(
            release / "athenaeum-claude-hook",
            f'{python} -m athenaeum.claude_code_adapter "$@"\n',
        )
        for tool in _HOOK_TOOLS:
            (self.bin / tool).symlink_to(shutil.which(tool))
        for decoy in ("python3", "athenaeum", "athenaeum-claude-hook"):
            _script(
                self.bin / decoy,
                f'echo "{decoy} $*" >> "{self.outside}"\n'
                "echo \"No module named 'athenaeum'\" >&2\nexit 1\n",
            )
        version = json.loads(_MANIFEST.read_text(encoding="utf-8"))["version"]
        _script(
            self.bin / "uv",
            f'printf "%s " "$@" | tr "\\n" " " | cut -c1-600 >> "{self.log}"\n'
            'while [ "$#" -gt 0 ] && [ "$1" != "--with" ]; do shift; done\n'
            f'[ "$2" = "athenaeum[mcp]=={version}" ] || exit 9\n'
            "shift 2\n"
            f'PATH="{release}:$PATH" exec "$@"\n',
        )
        if ready:
            marker = self.cache / "claude-code-plugin" / f"ready-mcp-{version}"
            marker.parent.mkdir(parents=True)
            marker.touch()

    def add_page(self, root: Path | None = None, name: str = _PAGE_NAME) -> None:
        wiki = (root or self.home / "knowledge") / "wiki"
        (wiki / "_schema").mkdir(parents=True, exist_ok=True)
        (wiki / f"ab12cd34-{name.lower().replace(' ', '-')}.md").write_text(
            f"---\nuid: ab12cd34\ntype: concept\nname: {name}\n"
            "description: Meets on Tuesdays at Coldharbour Hall.\n---\n\n"
            f"The {name} meets on Tuesdays at Coldharbour Hall.\n",
            encoding="utf-8",
        )

    def commands(self, event: str) -> list[str]:
        """The event's commands without the `|| true` that would hide a failure."""
        found = _iter_hook_commands({"hooks": {event: self.config[event]}})
        return [c.removesuffix(" || true").removesuffix(" 2>/dev/null") for c in found]

    def run(
        self, command: str, event: str, session: str = "s1"
    ) -> subprocess.CompletedProcess[str]:
        self.home.mkdir(exist_ok=True)
        payload = {
            "hook_event_name": event,
            "session_id": session,
            "prompt": f"When does the {_PAGE_NAME} meet?",
        }
        env = {
            "PATH": str(self.bin),
            "HOME": str(self.home),
            "CLAUDE_PLUGIN_ROOT": str(self.plugin),
            "ATHENAEUM_CACHE_DIR": str(self.default_cache),
            "ATHENAEUM_DISABLED": "",
            **self.env,
        }
        if "ATHENAEUM_CACHE_DIR" not in self.env:
            del env["ATHENAEUM_CACHE_DIR"]  # the case under test; HOME is a test folder
        return subprocess.run(
            ["sh", "-c", command],
            input=json.dumps(payload),
            env=child_environ(env),
            cwd=self.cwd,
            capture_output=True,
            text=True,
            timeout=90,
        )

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def ran_init(self) -> bool:
        return any(" athenaeum init " in call for call in self.calls())


def _broken_commands(install: _PluginOnly) -> list[tuple[str, int, str]]:
    """Run every hooks.json command; return those that failed or left the release."""
    broken = []
    for event in install.config:
        for command in install.commands(event):
            before = install.outside.read_text() if install.outside.exists() else ""
            result = install.run(command, event)
            after = install.outside.read_text() if install.outside.exists() else ""
            if result.returncode != 0 or "hook failed" in result.stdout or before != after:
                broken.append((command, result.returncode, result.stdout + result.stderr))
    return broken


@pytest.mark.parametrize("flat", [False, True], ids=["this-repo", "published-repo"])
def test_every_hook_command_works_with_only_uv(tmp_path: Path, flat: bool) -> None:
    install = _PluginOnly(tmp_path, flat=flat)
    install.add_page()
    assert _broken_commands(install) == []
    assert (install.cache / "wiki-index.db").is_file(), "session start built no index"
    (prompt,) = install.commands("UserPromptSubmit")
    output = json.loads(install.run(prompt, "UserPromptSubmit", session="s2").stdout)
    assert _PAGE_NAME in output["hookSpecificOutput"]["additionalContext"]
    assert install.calls()
    assert all(" --offline " in f" {c} " for c in install.calls()), "a hook may download"


def test_the_check_catches_hooks_that_run_athenaeum_from_outside(tmp_path: Path) -> None:
    """The counter-example: the two commands as they were before athenaeum#4371."""
    install = _PluginOnly(tmp_path)
    install.add_page()
    old = {
        "SessionStart": "session-start-recall",
        "UserPromptSubmit": "user-prompt-recall",
    }
    for event, script in old.items():
        command = f'"${{CLAUDE_PLUGIN_ROOT}}/../claude-code/{script}.sh" 2>/dev/null || true'
        install.config[event] = [{"matcher": "", "hooks": [{"command": command}]}]
    broken = [command for command, _, _ in _broken_commands(install)]
    for script in old.values():
        assert any(script in command for command in broken), broken


def test_hooks_add_nothing_and_skip_uv_before_the_release_is_ready(tmp_path: Path) -> None:
    install = _PluginOnly(tmp_path, ready=False)
    install.add_page()
    pinned = [
        (event, command)
        for event in install.config
        for command in install.commands(event)
        if re.search(r"--(index|session-start|user-prompt)-hook", command)
    ]
    assert len(pinned) == 3, pinned
    for event, command in pinned:
        started = time.monotonic()
        result = install.run(command, event)
        assert time.monotonic() - started < 5
        assert (result.returncode, result.stdout) == (0, ""), command
    assert install.calls() == []


def test_a_failing_hook_tells_the_user_once_per_session(tmp_path: Path) -> None:
    install = _PluginOnly(tmp_path)
    install.add_page()
    _script(tmp_path / "release" / "athenaeum-claude-hook", "echo boom >&2\nexit 2\n")
    (prompt,) = install.commands("UserPromptSubmit")

    first = install.run(prompt, "UserPromptSubmit")
    assert first.returncode == 0, "exit 2 would block the prompt"
    message = json.loads(first.stdout)["systemMessage"]
    assert "prompt-recall hook failed (exit 2)" in message
    log = install.cache / "claude-code-plugin" / "hook-prompt-recall.log"
    assert str(log) in message
    assert "boom" in log.read_text(encoding="utf-8")

    again = install.run(prompt, "UserPromptSubmit")
    assert (again.returncode, again.stdout) == (0, "")
    other = install.run(prompt, "UserPromptSubmit", session="s2")
    assert "systemMessage" in other.stdout


def test_a_release_gone_from_uv_cache_is_prepared_again(tmp_path: Path) -> None:
    install = _PluginOnly(tmp_path)
    install.add_page()
    _script(tmp_path / "bin" / "uv", "echo 'not in the cache' >&2\nexit 1\n")
    (prompt,) = install.commands("UserPromptSubmit")
    result = install.run(prompt, "UserPromptSubmit")
    assert result.returncode == 0
    assert "systemMessage" in result.stdout
    assert not list((install.cache / "claude-code-plugin").glob("ready-mcp-*"))


# ---------------------------------------------------------------------------
# athenaeum#4373: `init` runs for a store that was never set up, also when a
# hook or the server already made the folder, and never for anything else.
# ---------------------------------------------------------------------------


def test_the_launcher_knows_the_marker_athenaeum_writes(tmp_path: Path) -> None:
    script = _LAUNCHER.read_text(encoding="utf-8")
    start = script.index("STORE_MARKER='")
    end = script.index("\n\n#:", start)
    printed = subprocess.run(
        [shutil.which("bash"), "-c", script[start:end] + '\nprintf "%s\\n" "$STORE_MARKER"'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert printed == STORE_MARKER_CONFIG


#: A raw note's file name, as `remember` writes it.
_NOTE = "20261227T044723Z-e8c7475e.md"


#: The marker after a failed `athenaeum run`: 0.37.0 records the intake roots in
#: it before it looks for an API key. Copied from such a run.
_MARKER_AFTER_RUN = STORE_MARKER_CONFIG + "\nstorage:\n  intake_roots: []\n"

#: What 0.37.0 leaves half made, by how it got there.
_HALF_MADE = ("hook-first", "server-first", "failed-compile")


def _half_made(root: Path, how: str) -> None:
    """The decision-queue hook alone; or the server and a `remember` after it; or
    those followed by a compile that failed."""
    (root / "wiki").mkdir(parents=True)
    (root / "wiki" / "_decisions_queue.jsonl").touch()
    if how == "hook-first":
        return
    (root / "athenaeum.yaml").write_text(STORE_MARKER_CONFIG, encoding="utf-8")
    (root / "raw" / "claude-session").mkdir(parents=True)
    (root / "raw" / "claude-session" / _NOTE).write_text("A note.\n", encoding="utf-8")
    if how == "failed-compile":
        (root / "athenaeum.yaml").write_text(_MARKER_AFTER_RUN, encoding="utf-8")
        (root / ".athenaeum" / "journal" / "lease").mkdir(parents=True)
        (root / ".athenaeum" / "journal" / "lease" / "run").touch()
        (root / ".athenaeum.lock").touch()


def _start_server(install: _PluginOnly) -> None:
    result = install.run('"$CLAUDE_PLUGIN_ROOT/hooks/launcher.sh" serve </dev/null', "serve")
    assert result.returncode == 0, result.stderr


def _layout(root: Path) -> list[str]:
    """The files and folders of a store, without what varies from run to run."""
    skip = {".git", ".athenaeum", ".athenaeum.lock", "claude-session", _NOTE}
    return sorted(
        str(p.relative_to(root))
        for p in root.rglob("*")
        if not skip & set(p.relative_to(root).parts) and p.name != "_decisions_queue.jsonl"
    )


def _store_install(tmp_path: Path, name: str) -> _PluginOnly:
    """A plugin-only install whose server start stops after `init`."""
    install = _PluginOnly(tmp_path / name)
    release = tmp_path / name / "release"
    python = f'PYTHONPATH="{_REPO / "src"}" exec "{sys.executable}"'
    _script(release / "athenaeum", f'[ "$1" = serve ] && exit 0\n{python} -m athenaeum "$@"\n')
    for tool in ("git", "uname"):
        (tmp_path / name / "bin" / tool).symlink_to(shutil.which(tool))
    _script(tmp_path / name / "bin" / "claude", "exit 0\n")
    return install


def _assert_completed(store: Path, reference: Path, *, note: bool) -> None:
    assert _layout(store) == _layout(reference)
    config = (store / "athenaeum.yaml").read_text(encoding="utf-8")
    assert config == (reference / "athenaeum.yaml").read_text(encoding="utf-8")
    assert "\nllm:\n  provider: claude-cli\n" in config
    assert (store / ".git").is_dir()
    if note:
        assert (store / "raw" / "claude-session" / _NOTE).read_text() == "A note.\n"


@pytest.mark.parametrize("how", _HALF_MADE)
def test_a_half_made_store_is_completed_and_keeps_its_notes(tmp_path: Path, how: str) -> None:
    fresh = _store_install(tmp_path, "fresh")
    _start_server(fresh)
    late = _store_install(tmp_path, "late")
    store = late.home / "knowledge"
    _half_made(store, how)

    _start_server(late)

    assert late.ran_init()
    _assert_completed(store, fresh.home / "knowledge", note=how != "hook-first")
    before = _tree(store)
    _start_server(late)
    assert _tree(store) == before, "init ran again on a store that is set up"


@pytest.mark.parametrize("how", _HALF_MADE)
def test_the_init_command_completes_a_half_made_store(tmp_path: Path, how: str) -> None:
    """The command the session-start notice prints, on a store it was printed
    for: half made, with a file of the user's beside it."""
    fresh = _store_install(tmp_path, "fresh")
    _start_server(fresh)
    late = _store_install(tmp_path, "late")
    store = late.home / "knowledge"
    _half_made(store, how)
    (store / "diary.md").write_text("mine\n", encoding="utf-8")

    result = late.run(
        f'"$CLAUDE_PLUGIN_ROOT/hooks/launcher.sh" init --path "{store}"', "init"
    )

    assert result.returncode == 0, result.stderr
    (store / "diary.md").unlink()
    _assert_completed(store, fresh.home / "knowledge", note=how != "hook-first")


def test_the_marker_is_only_put_back_in_the_exact_case(tmp_path: Path) -> None:
    install = _store_install(tmp_path, "x")
    store = install.home / "knowledge"
    edited = _MARKER_AFTER_RUN + "search_backend: fts5\n"
    _make(store, {"athenaeum.yaml": edited})
    _start_server(install)
    assert (store / "athenaeum.yaml").read_text(encoding="utf-8") == edited


def _explicit_init(install: _PluginOnly, store: Path) -> subprocess.CompletedProcess[str]:
    return install.run(f'"$CLAUDE_PLUGIN_ROOT/hooks/launcher.sh" init --path "{store}"', "init")


def _assert_init_refused(install: _PluginOnly, store: Path, why: str) -> None:
    """Neither the server start nor the command runs `init`, and both say why."""
    before = _tree(store)
    server = install.run('"$CLAUDE_PLUGIN_ROOT/hooks/launcher.sh" serve </dev/null', "serve")
    assert server.returncode == 0, server.stderr
    command = _explicit_init(install, store)
    assert command.returncode != 0
    assert why in command.stderr
    assert not install.ran_init()
    assert _tree(store) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write any file")
def test_init_does_not_run_over_a_read_only_marker(tmp_path: Path) -> None:
    install = _store_install(tmp_path, "x")
    store = install.home / "knowledge"
    _half_made(store, "failed-compile")
    (store / "athenaeum.yaml").chmod(0o400)
    try:
        _assert_init_refused(install, store, "is read-only")
    finally:
        (store / "athenaeum.yaml").chmod(0o600)


def test_init_does_not_run_when_the_marker_cannot_be_written(tmp_path: Path) -> None:
    """As on a full disk: the file is left as it was, not emptied."""
    install = _store_install(tmp_path, "x")
    (tmp_path / "x" / "bin" / "mv").unlink()
    _script(tmp_path / "x" / "bin" / "mv", "exit 1\n")
    store = install.home / "knowledge"
    _half_made(store, "failed-compile")
    _assert_init_refused(install, store, "could not be written")


def test_init_does_not_run_over_a_symlinked_marker(tmp_path: Path) -> None:
    install = _store_install(tmp_path, "x")
    store = install.home / "knowledge"
    _half_made(store, "failed-compile")
    elsewhere = tmp_path / "athenaeum.yaml"
    (store / "athenaeum.yaml").rename(elsewhere)
    (store / "athenaeum.yaml").symlink_to(elsewhere)
    _assert_init_refused(install, store, "is a symlink")
    assert elsewhere.read_text(encoding="utf-8") == _MARKER_AFTER_RUN


def test_a_notice_mark_from_the_future_is_old(tmp_path: Path) -> None:
    install = _store_install(tmp_path, "x")
    _make(install.home / "knowledge", {"diary.md": "mine\n"})
    (command,) = [c for c in install.commands("SessionStart") if "--session-start-hook" in c]
    assert "not set up" in install.run(command, "SessionStart").stdout
    ahead = time.time() + 30 * 86400
    for mark in (install.cache / "claude-code-plugin" / "not-set-up").iterdir():
        os.utime(mark, (ahead, ahead))
    assert "not set up" in install.run(command, "SessionStart").stdout
    assert install.run(command, "SessionStart").stdout == ""


def test_a_file_that_appears_while_the_release_is_prepared_is_not_committed(
    tmp_path: Path,
) -> None:
    install = _store_install(tmp_path, "x")
    store = install.home / "knowledge"
    store.mkdir(parents=True)
    release = tmp_path / "x" / "release"
    python = f'PYTHONPATH="{_REPO / "src"}" exec "{sys.executable}"'
    _script(
        release / "athenaeum",
        f'[ "$1" = serve ] && exit 0\n'
        f'[ "$1" = --version ] && {{ echo mine > "{store}/diary.md"; exit 0; }}\n'
        f'{python} -m athenaeum "$@"\n',
    )

    _start_server(install)

    assert sorted(p.name for p in store.iterdir()) == ["diary.md"]


_NOT_OURS = {
    "a user's files": {"diary.md": "private\n"},
    "a user's wiki": {"wiki/home.md": "mine\n"},
    "a user's raw data": {"raw/data.csv": "1\n"},
    "a user's files beside the marker": {
        "athenaeum.yaml": STORE_MARKER_CONFIG,
        "diary.md": "private\n",
    },
    "pages beside the marker": {
        "athenaeum.yaml": STORE_MARKER_CONFIG,
        "wiki/page.md": "a page\n",
    },
    "own configuration": {"athenaeum.yaml": "search_backend: fts5\n", "wiki/_index.md": ""},
    "configuration only": {"athenaeum.yaml": "storage:\n  history: none\n"},
    "own repository": {".git/HEAD": "ref: refs/heads/main\n"},
    "only a raw data file": {"raw/data.csv": "1\n"},
    "raw photos and an empty wiki": {"raw/photos/a.cr2": "x\n", "wiki/": ""},
    "an inbox and editor settings": {"raw/inbox.md": "n\n", "wiki/.obsidian/app.json": "{}\n"},
    "only a hidden folder": {".obsidian/app.json": "{}\n"},
    "a foreign file among notes": {
        "athenaeum.yaml": STORE_MARKER_CONFIG,
        "raw/claude-session/20261227T044723Z-e8c7475e.md": "note\n",
        "raw/claude-session/mine.md": "mine\n",
    },
    "an empty folder under raw": {
        "athenaeum.yaml": STORE_MARKER_CONFIG,
        "raw/photos/": "",
    },
    "set up without history": {"wiki/_schema/types.md": "types\n"},
}


def _make(store: Path, files: dict[str, str]) -> None:
    """Write *files* under *store*; a name ending in ``/`` is an empty folder."""
    for name, text in files.items():
        if name.endswith("/"):
            (store / name).mkdir(parents=True, exist_ok=True)
        else:
            (store / name).parent.mkdir(parents=True, exist_ok=True)
            (store / name).write_text(text, encoding="utf-8")


def _run_hooks(install: _PluginOnly) -> str:
    """Every session-start and prompt hook; returns what they printed."""
    printed = ""
    for event in ("SessionStart", "UserPromptSubmit"):
        for command in install.commands(event):
            result = install.run(command, event)
            assert result.returncode == 0, result.stderr
            printed += result.stdout
    return printed


@pytest.mark.parametrize("case", sorted(_NOT_OURS))
def test_a_folder_set_up_otherwise_is_never_changed(tmp_path: Path, case: str) -> None:
    install = _store_install(tmp_path, "x")
    store = install.home / "knowledge"
    _make(store, _NOT_OURS[case])
    before = _tree(store)

    _start_server(install)

    assert _tree(store) == before
    assert not install.ran_init()


#: Folders the hooks may open: they carry what `init` writes.
_SET_UP = {"own configuration", "configuration only", "set up without history"}


@pytest.mark.parametrize("case", sorted(set(_NOT_OURS) - _SET_UP))
def test_hooks_then_server_leave_a_folder_that_is_not_a_store(tmp_path: Path, case: str) -> None:
    """The order of a real session start: what a hook writes must not make the
    server take the folder for its own."""
    install = _store_install(tmp_path, "x")
    store = install.home / "knowledge"
    _make(store, _NOT_OURS[case])
    before = _tree(store)

    printed = _run_hooks(install)
    _start_server(install)

    assert _tree(store) == before
    message = json.loads(
        next(line for line in printed.splitlines() if "not set up" in line)
    )["systemMessage"]
    assert f"'{install.plugin}/hooks/launcher.sh' init --path '{store}'" in message


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list any folder")
@pytest.mark.parametrize("closed", ["", "wiki", "raw"])
def test_a_folder_that_cannot_be_listed_is_left_alone(tmp_path: Path, closed: str) -> None:
    install = _store_install(tmp_path, "x")
    store = install.home / "knowledge"
    _make(store, {"athenaeum.yaml": STORE_MARKER_CONFIG, "wiki/page.md": "p\n", "raw/d.csv": ""})
    if not closed:
        shutil.rmtree(store)
        _make(store, {"diary.md": "private\n"})
    before = _tree(store)
    (store / closed).chmod(0o300)
    try:
        _run_hooks(install)
        _start_server(install)
    finally:
        (store / closed).chmod(0o700)
    assert _tree(store) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root can enter any folder")
@pytest.mark.parametrize("closed", ["", "wiki", "raw"])
def test_a_folder_that_cannot_be_entered_is_left_alone(tmp_path: Path, closed: str) -> None:
    """Mode 400: GNU `ls` lists the names and every file test fails, so the
    folder looks empty. The `ls` here does what GNU's does."""
    install = _store_install(tmp_path, "x")
    (tmp_path / "x" / "bin" / "ls").unlink()
    _script(tmp_path / "x" / "bin" / "ls", "exit 0\n")
    store = install.home / "knowledge"
    _half_made(store, "server-first")
    if not closed:
        shutil.rmtree(store)
        _make(store, {"diary.md": "private\n"})
    before = _tree(store)
    (store / closed).chmod(0o400)
    try:
        _start_server(install)
    finally:
        (store / closed).chmod(0o700)
    assert not install.ran_init()
    assert _tree(store) == before


@pytest.mark.parametrize("name", ['a "b" $HOME `id` c', "it's $(exit 3)"])
def test_the_printed_command_survives_any_folder_name(tmp_path: Path, name: str) -> None:
    install = _store_install(tmp_path, "x")
    store = tmp_path / name
    _make(store, {"diary.md": "mine\n"})
    (command,) = [c for c in install.commands("SessionStart") if "--session-start-hook" in c]
    result = install.run(f"KNOWLEDGE_ROOT={shlex.quote(str(store))} {command}", "SessionStart")
    message = json.loads(result.stdout)["systemMessage"]
    printed = message.split("run: ", 1)[1].rsplit(" (this adds", 1)[0]
    assert shlex.split(printed) == [
        f"{install.plugin}/hooks/launcher.sh",
        "init",
        "--path",
        str(store),
    ]
    echoed = subprocess.run(
        ["sh", "-c", f"printf '%s\\n' {printed}"], capture_output=True, text=True, check=True
    )
    assert echoed.stdout.splitlines()[-1] == str(store)


def test_the_notice_is_shown_once_a_day_for_a_folder(tmp_path: Path) -> None:
    install = _store_install(tmp_path, "x")
    store = install.home / "knowledge"
    _make(store, {"diary.md": "mine\n"})
    (command,) = [c for c in install.commands("SessionStart") if "--session-start-hook" in c]

    def notice(session: str, extra: str = "") -> str:
        return install.run(extra + command, "SessionStart", session=session).stdout

    assert "not set up" in notice("a")
    assert notice("b") == ""
    other = tmp_path / "other"
    _make(other, {"diary.md": "mine\n"})
    assert "not set up" in notice("c", f"KNOWLEDGE_ROOT='{other}' ")
    (mark_dir,) = [install.cache / "claude-code-plugin" / "not-set-up"]
    yesterday = time.time() - 25 * 3600
    for mark in mark_dir.iterdir():
        os.utime(mark, (yesterday, yesterday))
    assert "not set up" in notice("d")


@pytest.mark.parametrize("how", _HALF_MADE)
def test_hooks_say_nothing_about_a_store_the_server_will_set_up(tmp_path: Path, how: str) -> None:
    install = _store_install(tmp_path, "x")
    _half_made(install.home / "knowledge", how)
    before = _tree(install.home / "knowledge")
    assert "not set up" not in _run_hooks(install)
    assert _tree(install.home / "knowledge") == before


def test_no_session_start_or_prompt_hook_creates_the_knowledge_folder(tmp_path: Path) -> None:
    install = _PluginOnly(tmp_path)
    for event in install.config:
        for command in install.commands(event):
            assert install.run(command, event).returncode == 0, command
    assert not (install.home / "knowledge").exists()


def test_the_server_replaces_the_launcher_process(tmp_path: Path) -> None:
    """Claude Code stops the server by signalling the process it started, so
    that process must become uv, not a shell waiting for it."""
    bin_dir = _minimal_path_dir(tmp_path, with_uv=True)
    _script_path = bin_dir / "uv"
    _script_path.write_text('#!/bin/sh\necho "$$"\n', encoding="utf-8")
    (tmp_path / "kb").mkdir()
    process = subprocess.Popen(
        [str(_LAUNCHER), "serve", "--path", str(tmp_path / "kb")],
        env=child_environ({
            "PATH": str(bin_dir),
            "HOME": str(tmp_path),
            "ATHENAEUM_CACHE_DIR": str(tmp_path / "cache"),
            "CLAUDE_PLUGIN_ROOT": str(_PLUGIN_DIR),
        }),
        stdout=subprocess.PIPE,
        text=True,
    )
    out, _ = process.communicate(timeout=10)
    assert int(out.split()[-1]) == process.pid


def test_a_plain_script_with_nothing_to_add_is_not_a_failure(tmp_path: Path) -> None:
    """``/`` has no path segment to search for; the script exits 1 in silence."""
    install = _PluginOnly(tmp_path)
    install.add_page()
    (command,) = [c for c in install.commands("SessionStart") if "wiki-context" in c]
    result = install.run(f"cd / && {command}", "SessionStart")
    assert (result.returncode, result.stdout) == (0, "")


# ---------------------------------------------------------------------------
# The failure message, and the folder uv is started from.
# ---------------------------------------------------------------------------


def _fail_a_shell_hook(
    tmp_path: Path, cache: Path, payload: str
) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "bad.sh"
    _script(script, "exit 3\n")
    return subprocess.run(
        [str(_LAUNCHER), "--shell-hook", str(script)],
        input=payload,
        env=child_environ({
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "ATHENAEUM_CACHE_DIR": str(cache),
            "CLAUDE_PLUGIN_ROOT": str(_PLUGIN_DIR),
        }),
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_the_failure_message_is_json_for_any_log_path(tmp_path: Path) -> None:
    cache = tmp_path / 'a "quoted" back\\slash\ttab\nline'
    result = _fail_a_shell_hook(tmp_path, cache, '{"session_id": "s"}')
    message = json.loads(result.stdout)["systemMessage"]
    assert str(cache / "claude-code-plugin" / "hook-bad.log") in message


def test_a_failure_without_a_session_id_is_said_at_most_hourly(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    assert "systemMessage" in _fail_a_shell_hook(tmp_path, cache, "{}").stdout
    assert _fail_a_shell_hook(tmp_path, cache, "{}").stdout == ""
    (mark,) = (cache / "claude-code-plugin" / "hook-failed").iterdir()
    two_hours_ago = time.time() - 7200
    os.utime(mark, (two_hours_ago, two_hours_ago))
    assert "systemMessage" in _fail_a_shell_hook(tmp_path, cache, "{}").stdout
    assert _fail_a_shell_hook(tmp_path, cache, "{}").stdout == ""


def test_old_failure_marks_are_pruned(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    marks = cache / "claude-code-plugin" / "hook-failed"
    marks.mkdir(parents=True)
    for name, days in (("old--bad", 30), ("recent--bad", 1)):
        (marks / name).touch()
        then = time.time() - days * 86400
        os.utime(marks / name, (then, then))
    _fail_a_shell_hook(tmp_path, cache, '{"session_id": "new"}')
    assert sorted(p.name for p in marks.iterdir()) == ["new--bad", "recent--bad"]


def test_a_release_that_cannot_be_imported_is_prepared_again(tmp_path: Path) -> None:
    install = _PluginOnly(tmp_path)
    install.add_page()
    _script(tmp_path / "release" / "athenaeum-claude-hook", "exit 2\n")
    _script(tmp_path / "release" / "python", 'case "$*" in *athenaeum*) exit 1 ;; esac\n')
    (prompt,) = install.commands("UserPromptSubmit")
    install.run(prompt, "UserPromptSubmit")
    assert not list((install.cache / "claude-code-plugin").glob("ready-mcp-*"))


def test_uv_starts_from_the_root_and_the_command_from_the_folder(tmp_path: Path) -> None:
    """A `uv` that is a version manager's shim picks a Python from the folder it
    is started in, before `--directory` can apply."""
    bin_dir = _minimal_path_dir(tmp_path, with_uv=True)
    (bin_dir / "uv").write_text('#!/bin/sh\npwd\necho "$@"\n', encoding="utf-8")
    result = subprocess.run(
        [str(_LAUNCHER), "status"],
        env=child_environ({
            "PATH": str(bin_dir),
            "HOME": str(tmp_path),
            "ATHENAEUM_CACHE_DIR": str(tmp_path / "cache"),
            "CLAUDE_PLUGIN_ROOT": str(_PLUGIN_DIR),
        }),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    started, args = result.stdout.splitlines()[0], result.stdout
    assert started == "/"
    assert str(tmp_path) in args, "the command is not sent back to the folder"


def test_a_starting_folder_that_is_gone_is_not_an_error(tmp_path: Path) -> None:
    bin_dir = _minimal_path_dir(tmp_path, with_uv=True)
    (bin_dir / "rmdir").symlink_to(shutil.which("rmdir"))
    gone = tmp_path / "gone"
    gone.mkdir()
    result = subprocess.run(
        [
            shutil.which("bash"),
            "-c",
            'cd "$1" && rmdir "$1" && unset PWD && exec env -u PWD "$2" status',
            "-",
            str(gone),
            str(_LAUNCHER),
        ],
        env=child_environ({
            "PATH": str(bin_dir),
            "HOME": str(tmp_path),
            "ATHENAEUM_CACHE_DIR": str(tmp_path / "cache"),
            "CLAUDE_PLUGIN_ROOT": str(_PLUGIN_DIR),
        }),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "unbound" not in result.stderr


# ---------------------------------------------------------------------------
# athenaeum#4374: `/athenaeum:compile`, a compile a plugin user can type. No
# hook compiles.
# ---------------------------------------------------------------------------

_COMPILE_COMMAND = _PLUGIN_DIR / "commands" / "compile.md"


def test_compile_command_runs_the_launcher_with_the_configured_path() -> None:
    text = _COMPILE_COMMAND.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    frontmatter = text.split("---\n")[1]
    assert "description:" in frontmatter
    # Claude must not start a compile (it uses the model) on its own.
    assert "disable-model-invocation: true" in frontmatter
    lines = [line for line in text.splitlines() if "launcher.sh" in line]
    assert lines == [
        '"${CLAUDE_PLUGIN_ROOT}/hooks/launcher.sh" compile '
        "--path '${user_config.knowledgePath}'"
    ]
    assert (_PLUGIN_DIR / "hooks" / "launcher.sh").is_file()
    assert "not logged in" in text and "/login" in text


def test_no_hook_compiles() -> None:
    hooks = json.loads(_HOOKS_JSON.read_text(encoding="utf-8"))
    for command in _iter_hook_commands(hooks):
        words = command.replace('"', " ").split()
        assert not {"compile", "run", "session-end", "ingest", "drain"} & set(words), command


def _compile(
    tmp_path: Path, path_arg: str, *, run_output: str, run_rc: int = 0
) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    bin_dir, log = _stubbed_path_dir(tmp_path)
    for tool in ("cat", "ls", "mkdir", "tail"):
        if not (bin_dir / tool).exists():
            (bin_dir / tool).symlink_to(shutil.which(tool))
    (tmp_path / "run-output").write_text(run_output, encoding="utf-8")
    (bin_dir / "uv").write_text(
        "#!/bin/sh\n"
        f'echo "uv $*" >> "{log}"\n'
        'case " $* " in\n'
        # `init` sets the folder up, as the real one does.
        '  *" athenaeum init --path "*) for a in "$@"; do last="$a"; done; '
        'mkdir -p "$last/wiki/_schema" ;;\n'
        f'  *" athenaeum run "*) cat "{tmp_path / "run-output"}" >&2; exit {run_rc} ;;\n'
        '  *" athenaeum status "*) echo "Raw files pending:    2"; echo "Kill switch: on" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    home = tmp_path / "home"
    (home / "knowledge" / "wiki" / "_schema").mkdir(parents=True)
    result = _run_launcher(
        "compile",
        "--path",
        path_arg,
        tmp_path=tmp_path,
        path_dir=bin_dir,
        cache_dir=tmp_path / "cache",
        extra_env={"HOME": str(home)},
    )
    return result, log.read_text(encoding="utf-8").splitlines(), home


@pytest.mark.parametrize("path_arg", ["", "${user_config.knowledgePath}", "~/knowledge"])
def test_launcher_compile_runs_the_pinned_release_and_reports(
    tmp_path: Path, path_arg: str
) -> None:
    result, calls, home = _compile(
        tmp_path,
        path_arg,
        run_output=(
            "INFO athenaeum: heartbeat noise\n"
            "INFO athenaeum.librarian [run:1] Done: 3 created, 1 updated, 0 escalated\n"
        ),
    )
    assert result.returncode == 0, result.stderr
    version = json.loads(_MANIFEST.read_text(encoding="utf-8"))["version"]
    guarded = "uv run --no-project --isolated --directory / --python 3.13"
    assert calls[0].startswith(f"{guarded} --with athenaeum[mcp]=={version} sh -c "), calls[0]
    assert calls[0].endswith(
        f" athenaeum run --path {home}/knowledge --max-runtime 480 --wait 30"
    ), calls[0]
    assert "Done: 3 created, 1 updated" in result.stdout
    assert "Raw files pending:    2" in result.stdout
    assert "heartbeat noise" not in result.stdout
    assert "Kill switch" not in result.stdout


def test_launcher_compile_says_when_every_note_is_on_hold(tmp_path: Path) -> None:
    held = "INFO athenaeum.librarian [run:1] Nothing compiled: 2 raw file(s) found, all on hold."
    store = tmp_path / "kb"
    (store / "wiki" / "_schema").mkdir(parents=True)
    result, _calls, _home = _compile(tmp_path, str(store), run_output=held + "\n")
    assert held in result.stdout


def test_launcher_compile_passes_on_a_failure_and_its_reason(tmp_path: Path) -> None:
    reason = "ERROR athenaeum.librarian: claude CLI is not logged in. Run `claude`"
    result, calls, _home = _compile(
        tmp_path, str(tmp_path / "kb"), run_output=reason + "\n", run_rc=1
    )
    assert result.returncode == 1
    assert "claude CLI is not logged in" in result.stdout
    assert "exit code 1" in result.stdout
    # A configured folder that is missing is created first, then compiled.
    init = next(i for i, c in enumerate(calls) if " athenaeum init --path " in c)
    run = next(i for i, c in enumerate(calls) if f"athenaeum run --path {tmp_path / 'kb'} " in c)
    assert init < run


def test_compile_leaves_a_folder_that_is_not_a_store_and_says_what_to_run(
    tmp_path: Path,
) -> None:
    install = _store_install(tmp_path, "x")
    store = tmp_path / "it's mine"
    _make(store, {"diary.md": "private\n"})
    before = _tree(store)

    result = install.run(
        f'"$CLAUDE_PLUGIN_ROOT/hooks/launcher.sh" compile --path {shlex.quote(str(store))}',
        "compile",
    )

    assert result.returncode == 1
    assert _tree(store) == before
    assert "not set up" in result.stdout
    # Claude reads this first, and `init` commits the user's files.
    assert "do not run the next command without asking the user first" in result.stdout
    assert shlex.split(result.stdout.splitlines()[-1]) == [
        f"{install.plugin}/hooks/launcher.sh",
        "init",
        "--path",
        str(store),
    ]
    assert not any(" athenaeum run " in call for call in install.calls())


# ---------------------------------------------------------------------------
# athenaeum#4389: every hook works on the `knowledgePath` option's folder and
# on ATHENAEUM_CACHE_DIR, and no prompt is answered from another folder.
# ---------------------------------------------------------------------------

_OPTION = "CLAUDE_PLUGIN_OPTION_KNOWLEDGEPATH"
_OTHER_NAME = "Larkfen Rowing Club"


def _prompt_context(install: _PluginOnly, session: str) -> str:
    """What the prompt hook adds to a question naming the chess society."""
    (command,) = install.commands("UserPromptSubmit")
    result = install.run(command, "UserPromptSubmit", session=session)
    assert result.returncode == 0, result.stderr
    assert "hook failed" not in result.stdout, result.stdout
    if not result.stdout:
        return ""
    return json.loads(result.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")


def _session_start(install: _PluginOnly) -> str:
    """Run every SessionStart hook; return what they print."""
    printed = []
    for command in install.commands("SessionStart"):
        result = install.run(command, "SessionStart")
        assert result.returncode == 0, (command, result.stderr)
        assert "hook failed" not in result.stdout, result.stdout
        printed.append(result.stdout)
    return "".join(printed)


@pytest.mark.parametrize(
    "setting",
    ["{home}/notes", "~/notes", "{home}/my notes/", "~/it's $(touch pwned) `id`;&"],
    ids=["absolute", "tilde", "space", "metacharacters"],
)
def test_every_hook_works_on_the_chosen_folder(tmp_path: Path, setting: str) -> None:
    install = _PluginOnly(tmp_path)
    value = setting.format(home=install.home)
    chosen = Path(value.replace("~", str(install.home), 1))
    install.add_page(chosen)
    for other in (install.home / "knowledge", install.home / "from-env"):
        install.add_page(other, _OTHER_NAME)
    install.env.update(
        {
            _OPTION: value,
            "KNOWLEDGE_ROOT": str(install.home / "from-env"),
            "KNOWLEDGE_WIKI_PATH": str(install.home / "from-env" / "wiki"),
        }
    )
    install.cwd = install.home / "larkfen"  # what wiki-context-inject.sh matches on
    install.cwd.mkdir()

    printed = _session_start(install)

    assert _PAGE_NAME in printed, "the folder's pages were not named at session start"
    assert _OTHER_NAME not in printed
    context = _prompt_context(install, "s2")
    assert _PAGE_NAME in context
    assert _OTHER_NAME not in context
    for command in install.commands("PreCompact"):
        assert "remember" in install.run(command, "PreCompact").stdout
    assert not list(tmp_path.rglob("pwned"))


@pytest.mark.parametrize(
    "option",
    [None, "", "${user_config.knowledgePath}", "~/knowledge"],
    ids=["absent", "empty", "literal", "manifest-default"],
)
@pytest.mark.parametrize("from_env", [True, False], ids=["KNOWLEDGE_ROOT", "default"])
def test_without_the_option_knowledge_root_then_the_default_apply(
    tmp_path: Path, option: str | None, from_env: bool
) -> None:
    install = _PluginOnly(tmp_path)
    default, named = install.home / "knowledge", install.home / "from-env"
    used, unused = (named, default) if from_env else (default, named)
    install.add_page(used)
    install.add_page(unused, _OTHER_NAME)
    if from_env:
        install.env["KNOWLEDGE_ROOT"] = str(named)
    if option is not None:
        install.env[_OPTION] = option

    _session_start(install)
    context = _prompt_context(install, "s2")

    assert _PAGE_NAME in context
    assert _OTHER_NAME not in context


@pytest.mark.parametrize(
    "cache_setting",
    [None, "elsewhere/cache", "~/tilde cache"],
    ids=["unset", "set", "tilde"],
)
def test_the_index_and_the_prompt_hook_share_the_cache_folder(
    tmp_path: Path, cache_setting: str | None
) -> None:
    if cache_setting == "elsewhere/cache":
        cache_setting = str(tmp_path / "home" / cache_setting)
    install = _PluginOnly(tmp_path, cache_setting=cache_setting)
    install.add_page()

    _session_start(install)

    assert (install.cache / "wiki-index.db").is_file()
    assert (install.cache / "config.env").is_file()
    if cache_setting is not None:
        assert not (install.default_cache / "wiki-index.db").exists()
        assert not (install.default_cache / "config.env").exists()
    assert _PAGE_NAME in _prompt_context(install, "s2")


def test_an_index_left_in_the_old_place_is_not_used_or_touched(tmp_path: Path) -> None:
    install = _PluginOnly(tmp_path, cache_setting="~/new-cache")
    install.add_page(name=_OTHER_NAME)
    # What an earlier version left: an index of other pages in the default place.
    del install.env["ATHENAEUM_CACHE_DIR"]
    marker = next((install.cache / "claude-code-plugin").glob("ready-mcp-*"))
    (install.default_cache / "claude-code-plugin").mkdir(parents=True)
    (install.default_cache / "claude-code-plugin" / marker.name).touch()
    _session_start(install)
    old = (install.default_cache / "wiki-index.db").read_bytes()
    install.env["ATHENAEUM_CACHE_DIR"] = str(install.cache)
    next((install.home / "knowledge" / "wiki").glob("ab12*.md")).unlink()
    install.add_page()

    context = _prompt_context(install, "s2")
    assert _OTHER_NAME not in context, "answered from the old index"
    _session_start(install)

    context = _prompt_context(install, "s3")
    assert _PAGE_NAME in context
    assert _OTHER_NAME not in context
    assert (install.default_cache / "wiki-index.db").read_bytes() == old


def _switch_folder(install: _PluginOnly) -> None:
    """Index ``~/knowledge``, then choose a folder with a different page."""
    install.add_page(name=_OTHER_NAME)
    _session_start(install)
    assert _OTHER_NAME in _prompt_context(install, "before")
    install.add_page(install.home / "notes")
    install.env[_OPTION] = "~/notes"


@pytest.mark.parametrize("recorded", [True, False], ids=["this-version", "earlier-version"])
def test_an_index_of_another_folder_is_replaced_at_session_start(
    tmp_path: Path, recorded: bool
) -> None:
    install = _PluginOnly(tmp_path)
    _switch_folder(install)
    if recorded:
        context = _prompt_context(install, "s2")
        assert _OTHER_NAME not in context, "answered from another folder"
    else:  # an earlier version's index records no folder
        with sqlite3.connect(install.cache / "wiki-index.db") as conn:
            conn.execute("DROP TABLE index_source")
        # Its folder is unknown, so it answers until the next session start.
        assert _OTHER_NAME in _prompt_context(install, "s2")

    _session_start(install)

    context = _prompt_context(install, "s3")
    assert _PAGE_NAME in context
    assert _OTHER_NAME not in context


def test_the_vector_index_of_another_folder_neither_answers_nor_counts_as_fresh(
    tmp_path: Path,
) -> None:
    from athenaeum.context import _vector_is_of
    from athenaeum.search import build_fts5_index, vector_refresh_needed
    from athenaeum.storage import facade_for

    root, cache = tmp_path / "store", tmp_path / "cache"
    (root / "wiki").mkdir(parents=True)
    build_fts5_index(facade_for(root), cache)
    wiki = str((root / "wiki").resolve())
    (cache / "wiki-vectors").mkdir()
    manifest = cache / "vector-manifest.json"

    for recorded, usable in ((str(tmp_path / "other"), False), (None, False), (wiki, True)):
        record = {"version": 3, "hashes": {}, "built_at": time.time() + 60}
        if recorded is not None:
            record["wiki_root"] = recorded
        manifest.write_text(json.dumps(record), encoding="utf-8")
        assert _vector_is_of(cache, wiki, wiki) is usable, recorded
        assert vector_refresh_needed(cache, 0.0) is not usable, recorded


def test_the_rebuild_script_writes_to_the_named_cache_folder(tmp_path: Path) -> None:
    install = _PluginOnly(tmp_path, cache_setting="~/new-cache")
    install.add_page()
    install.env["ATHENAEUM_PYTHON"] = str(tmp_path / "release" / "python")
    install.cache.mkdir(parents=True, exist_ok=True)
    # Where the script looks for the backend; fts5 needs no embedding model.
    (install.cache / "config.env").write_text("SEARCH_BACKEND=fts5\n", encoding="utf-8")

    result = install.run(
        'bash "$CLAUDE_PLUGIN_ROOT/../claude-code/rebuild-index.sh"', "SessionEnd"
    )

    assert result.returncode == 0, result.stderr
    assert (install.cache / "wiki-index.db").is_file()
    assert not (install.default_cache / "wiki-index.db").exists()


def test_a_vector_build_for_another_folder_replaces_the_index(tmp_path: Path) -> None:
    pytest.importorskip("chromadb")
    from athenaeum.search import build_vector_index, query_vector_index, vector_source
    from athenaeum.storage import facade_for

    cache = tmp_path / "cache"
    for folder, name in (("one", _OTHER_NAME), ("two", _PAGE_NAME)):
        wiki = tmp_path / folder / "wiki"
        wiki.mkdir(parents=True)
        (wiki / f"{folder}.md").write_text(f"---\nname: {name}\n---\n\n{name}.\n", "utf-8")
        build_vector_index(facade_for(wiki.parent), cache)
        assert vector_source(cache) == str(wiki.resolve())

    hits = query_vector_index("Larkfen", cache, n=5)
    assert [filename for filename, _name, _score in hits] == ["two.md"]
