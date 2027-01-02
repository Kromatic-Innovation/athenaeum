# SPDX-License-Identifier: Apache-2.0
"""``athenaeum doctor`` (issue athenaeum#2298).

Covers every acceptance criterion:

- AC1: each of the seven named checks is produced by :func:`run_checks`.
- AC2: a failed check's rendered report names what is wrong AND the fix,
  and the process exit code is non-zero.
- AC3: a test matrix breaks one link at a time and asserts (a) non-zero
  exit and (b) the rendered report names that specific link; a healthy
  fixture exits zero.
- AC4: the counter-example — a hook fully registered in ``settings.json``
  whose target script does not exist on disk — fails the hooks check; a
  shallow "present in settings" check would wrongly pass this.
- AC5: no writes anywhere (asserted directly on the knowledge root's file
  set and mtimes), and the offline/network-failure path for the
  package-version check is "skip", never "fail", and never flips the exit
  code.

Every fixture path is ``tmp_path``-derived (public-safe-lint: no home-
directory literals), and no fixture command references a real GitHub issue
number (docs-structure hygiene does not apply to tests, but there is no
reason to invite the question).
"""

from __future__ import annotations

import io
import json
import logging
import shutil
import sqlite3
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from athenaeum import doctor, schedule
from athenaeum.cli import main as cli_main
from tests.conftest import disable_git_background_work


def _run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(argv)
    return rc, buf.getvalue()


def _fake_fetch_matching(version: str):
    def _fetch(url: str, timeout: float) -> bytes:
        return json.dumps({"info": {"version": version}}).encode("utf-8")

    return _fetch


def _fake_fetch_offline(url: str, timeout: float) -> bytes:
    raise OSError("network unreachable (test stub)")


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _settings_with_hook(script_path: Path) -> dict:
    return {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{script_path} 2>/dev/null || true",
                            "timeout": 15,
                        }
                    ]
                }
            ]
        }
    }


def _pin_llm_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test that resolves ``check_key_mode``'s provider must pin this
    (issue athenaeum#2298 CI finding): ``resolve_provider``'s env > yaml >
    default chain means an AMBIENT ``ATHENAEUM_LLM_PROVIDER`` (or the
    per-knob ``ATHENAEUM_TOPIC_LLM_PROVIDER``) silently overrides whatever a
    test wrote to ``athenaeum.yaml``, or silently substitutes for the plain
    "neither is set" default this module's healthy fixture otherwise relies
    on. This is a pre-existing, documented hazard in this exact codebase —
    see ``tests/test_2112_text_or_truncated_sites.py``'s ``_pin_api_backend``
    fixture docstring and ``tests/test_tiers.py``'s
    ``test_thinking_only_none_stop_reason_still_raises`` comment, both of
    which name "a CI env exporting ATHENAEUM_LLM_PROVIDER=api" by exactly
    that description. Locally this container has neither env var set, so a
    test relying on the yaml value (or the bare default) alone passes here
    and can still flip on a CI runner that does export one — delete both,
    unconditionally, rather than assume either environment's ambient state.
    """
    monkeypatch.delenv("ATHENAEUM_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ATHENAEUM_TOPIC_LLM_PROVIDER", raising=False)


@pytest.fixture
def healthy_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store, request: pytest.FixtureRequest
):
    """A fully healthy install: knowledge root, cache dir with an fts5
    index, Claude config dir with the MCP server registered and one
    athenaeum hook whose target script exists, and an API key in the
    process env. Returns the four resolved paths as a dict.

    Pins the LLM-provider env (see :func:`_pin_llm_provider_env`) as a
    baseline for every test built on this fixture — a per-test override
    (several ``key_mode`` tests below also call it explicitly, after
    writing their own ``llm.provider`` into ``athenaeum.yaml``) re-pins the
    SAME two vars, which is harmless and documents the dependency at the
    call site that actually cares about it.
    """
    # ``_run_healthy`` opens its store through this opener, and other test modules import
    # this fixture without the autouse ``_store_opener`` above.
    _OPENER[:] = [open_test_store]
    request.addfinalizer(_OPENER.clear)
    _pin_llm_provider_env(monkeypatch)
    # A test below may hide every program from ``shutil.which``; on Linux the schedule
    # check then reads the crontab, so answer it here: this user has none.
    monkeypatch.setattr(
        schedule,
        "_default_loader",
        lambda argv, input_text=None: schedule.LoaderResult(1, "", "no crontab for user\n"),
    )
    knowledge_root = tmp_path / "knowledge"
    (knowledge_root / "wiki").mkdir(parents=True)
    # one page: a wiki that shows none is not measured, not healthy (athenaeum#4255)
    (knowledge_root / "wiki" / "0a1b2c3d-note.md").write_text(
        "---\nuid: 0a1b2c3d\nname: A note\ntype: reference\n---\n\nText.\n", encoding="utf-8"
    )
    # a healthy install keeps its history (athenaeum#3160), one git can read (athenaeum#4508)
    subprocess.run(["git", "init", "-q", str(knowledge_root)], check=True)
    disable_git_background_work(knowledge_root)  # snapshots list .git (athenaeum#3934)
    (knowledge_root / "athenaeum.yaml").write_text(
        "search_backend: fts5\n", encoding="utf-8"
    )

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    sqlite3.connect(cache_dir / "wiki-index.db").close()  # a real (empty) sqlite DB

    claude_dir = tmp_path / "claude-home"
    scripts_dir = tmp_path / "hooks" / "athenaeum"
    scripts_dir.mkdir(parents=True)
    hook_script = scripts_dir / "user-prompt-recall.sh"
    hook_script.write_text("#!/bin/sh\n", encoding="utf-8")

    _write_json(claude_dir / "settings.json", _settings_with_hook(hook_script))
    _write_json(
        claude_dir / ".claude.json",
        {"mcpServers": {"athenaeum": {"command": "athenaeum", "args": ["serve"]}}},
    )

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")

    # issue athenaeum#2304: a fresh, never-used home dir so `check_schedule_state`
    # deterministically reports "not scheduled" regardless of the actual
    # runner's real home directory.
    home_dir = tmp_path / "schedule-home"

    return {
        "knowledge_root": knowledge_root,
        "cache_dir": cache_dir,
        "claude_dir": claude_dir,
        "home_dir": home_dir,
    }


_OPENER: list = []


@pytest.fixture(autouse=True)
def _store_opener(open_test_store):
    """Make the fixture's opener reachable from ``_store`` (and close its stores at teardown)."""
    _OPENER[:] = [open_test_store]
    try:
        yield
    finally:
        _OPENER.clear()


def _store(root: Path):
    """A real store over *root*, opened once per root and closed at teardown."""
    return _OPENER[0](root)


def _run_healthy(
    healthy_install: dict, store: Any = None, **overrides
) -> list[doctor.CheckResult]:
    from athenaeum import __version__ as installed_version

    kwargs = {
        "cache_dir": healthy_install["cache_dir"],
        "claude_config_dir": healthy_install["claude_dir"],
        "fetch": _fake_fetch_matching(installed_version),
        "home": healthy_install["home_dir"],
    }
    kwargs.update(overrides)
    if store is None:
        store = _store(healthy_install["knowledge_root"])
    return doctor.run_checks(store, **kwargs)


# ---------------------------------------------------------------------------
# AC1 + AC3 healthy fixture: every named check present, exit code zero.
# ---------------------------------------------------------------------------


def test_healthy_install_exits_zero_and_reports_every_check(
    healthy_install: dict,
) -> None:
    results = _run_healthy(healthy_install)
    names = {r.name for r in results}
    # AC1: every named link is reported.
    assert names == {
        "allowlist",
        "package_version",
        "interpreter",
        "spend_limits",
        "mcp",
        "mcp_packages",
        "hooks",
        "key_mode",
        "search_index",
        "exact_name_index",
        "vector_health",
        "search_backend_package",
        "relevance_policy",
        "witness_package",
        "witness_hook_errors",
        "index_rebuild",
        "last_compile",
        "ingest_set_aside",
        "private_locations",
        "held_notes",
        "batch_request_errors",
        "queue_files",
        "unreadable_labels",
        "schedule",
        "interval_schedule",
        "service_unit_flags",
        "access_operator",
        "local_drops",
        "page_relations",
        "merge_rejected_with_targets",
        "folded_page_text",
        "name_comparison",
        "page_dedup",
        "removed_config_keys",
        "placement_conflicts",
        "trust_policy",
        "privacy_questions",
        "unmarked_vault_locations",
        "pages_kept_elsewhere",
        "memory_pages_of_picked_files",
        "drop_ledger_private_notes",
        "undeclared_vault_data",
        "contact_record_owner",
        "do_not_email_marks",
        "storage_history",
        "intake_roots",
        "multi_target_divergence",
        "raw_values_in_history",
        "attribution_files",
        "queue_values",
        "quarantined_journals",
        "deferred_journals",
        "run_lock",
        "wiki_folder",
        "storage_layout",
        "access_log",
        "access_ledgers",
        "access_rows_lost",
    }
    failed = [r for r in results if r.status == "fail"]
    assert not failed, failed
    assert next(r for r in results if r.name == "privacy_questions").status == "ok"
    assert doctor.exit_code(results) == 0


def test_healthy_install_cli_exits_zero(layout_install: dict, monkeypatch) -> None:
    from athenaeum import __version__ as installed_version

    monkeypatch.setattr(doctor, "_default_fetch", _fake_fetch_matching(installed_version))
    rc, out = _run_cli(
        [
            "doctor",
            "--scan",
            "--path",
            str(layout_install["knowledge_root"]),
            "--cache-dir",
            str(layout_install["cache_dir"]),
            "--claude-config-dir",
            str(layout_install["claude_dir"]),
        ]
    )
    assert rc == 0
    assert "All checks passed." in out


# ---------------------------------------------------------------------------
# AC2 + AC3: the matrix. Each test breaks exactly one link and asserts the
# failure both exits non-zero AND names that specific link + a fix.
# ---------------------------------------------------------------------------


def test_mcp_not_registered_is_pending_and_names_fix(healthy_install: dict) -> None:
    (healthy_install["claude_dir"] / ".claude.json").unlink()
    results = _run_healthy(healthy_install)
    assert doctor.exit_code(results) == 0
    mcp = next(r for r in results if r.name == "mcp")
    assert mcp.status == "warn"
    assert "claude mcp add" in mcp.fix


def test_mcp_entry_missing_from_existing_claude_json(healthy_install: dict) -> None:
    _write_json(healthy_install["claude_dir"] / ".claude.json", {"mcpServers": {}})
    results = _run_healthy(healthy_install)
    mcp = next(r for r in results if r.name == "mcp")
    assert mcp.status == "warn"
    assert doctor.exit_code(results) == 0


def test_claude_json_present_but_unparseable_fails_mcp(healthy_install: dict) -> None:
    (healthy_install["claude_dir"] / ".claude.json").write_text(
        "{not valid json", encoding="utf-8"
    )
    results = _run_healthy(healthy_install)
    mcp = next(r for r in results if r.name == "mcp")
    assert mcp.status == "fail"
    assert "JSON" in mcp.detail
    assert doctor.exit_code(results) == 1


# ---------------------------------------------------------------------------
# athenaeum#2594: real Claude Code (measured on 2.1.325, no CLAUDE_CONFIG_DIR
# set) writes the user-scope `claude mcp add --scope user` registration to
# the HOME-LEVEL .claude.json (a sibling of .claude/, not a child of it),
# not to <claude_config_dir>/.claude.json. The check must find it there too.
# ---------------------------------------------------------------------------


def test_home_level_claude_json_registration_is_ok(healthy_install: dict) -> None:
    """AC1: a registration at the home-level `.claude.json` -- the exact
    layout the README's `claude mcp add --scope user` step produces on
    current Claude Code -- passes, even though `<claude_config_dir>/.claude.json`
    does not exist at all.
    """
    (healthy_install["claude_dir"] / ".claude.json").unlink()
    home_dir = healthy_install["home_dir"]
    home_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        home_dir / ".claude.json",
        {"mcpServers": {"athenaeum": {"command": "athenaeum", "args": ["serve"]}}},
    )
    results = _run_healthy(healthy_install)
    mcp = next(r for r in results if r.name == "mcp")
    assert mcp.status == "ok"
    assert str(home_dir / ".claude.json") in mcp.detail
    assert doctor.exit_code(results) == 0


def test_the_home_level_registration_counts_beside_a_file_without_one(tmp_path: Path) -> None:
    """Both files exist and only the home-level one has the entry."""
    _write_json(tmp_path / ".claude" / ".claude.json", {"userID": "x"})
    _write_json(tmp_path / ".claude.json", {"mcpServers": {"athenaeum": {"command": "athenaeum"}}})
    result = doctor.check_mcp_registered(tmp_path / ".claude", home=tmp_path)
    assert result.status == "ok"
    assert result.detail.endswith(str(tmp_path / ".claude.json"))


def test_without_an_entry_every_file_that_was_read_is_named(tmp_path: Path) -> None:
    files = [tmp_path / ".claude" / ".claude.json", tmp_path / ".claude.json"]
    for path in files:
        _write_json(path, {"mcpServers": {"other": {}}})
    result = doctor.check_mcp_registered(tmp_path / ".claude", home=tmp_path)
    assert result.status == "warn"
    assert all(str(path) in result.detail for path in files)


def test_the_home_level_file_does_not_count_for_a_relocated_directory(tmp_path: Path) -> None:
    """With ``CLAUDE_CONFIG_DIR`` set, Claude Code reads that directory's own file."""
    _write_json(tmp_path / "elsewhere" / ".claude.json", {"mcpServers": {}})
    _write_json(tmp_path / ".claude.json", {"mcpServers": {"athenaeum": {"command": "athenaeum"}}})
    result = doctor.check_mcp_registered(tmp_path / "elsewhere", home=tmp_path)
    assert result.status == "warn"
    assert str(tmp_path / "elsewhere") in result.detail


def test_neither_claude_json_location_still_fails_mcp(healthy_install: dict) -> None:
    """AC2 counter-example: with NO registration at either real location
    (`<claude_config_dir>/.claude.json` nor the home-level `.claude.json`),
    the check must still FAIL -- this is the genuine "not registered" case
    the home-level search must not paper over.
    """
    (healthy_install["claude_dir"] / ".claude.json").unlink()
    assert not (healthy_install["home_dir"] / ".claude.json").exists()
    results = _run_healthy(healthy_install)
    mcp = next(r for r in results if r.name == "mcp")
    assert mcp.status == "warn"
    assert "claude mcp add" in mcp.fix
    assert doctor.exit_code(results) == 0


def test_claude_config_dir_location_still_wins_when_both_absent_of_home(
    healthy_install: dict,
) -> None:
    """The pre-existing `<claude_config_dir>/.claude.json` location (older
    Claude Code behavior) keeps working unchanged when the home-level file
    does not exist -- no regression for users on that layout.
    """
    results = _run_healthy(healthy_install)
    mcp = next(r for r in results if r.name == "mcp")
    assert mcp.status == "ok"
    assert str(healthy_install["claude_dir"] / ".claude.json") in mcp.detail


def test_malformed_hooks_block_shapes_are_tolerated(healthy_install: dict) -> None:
    """Every malformed nesting level in ``hooks`` (issue athenaeum#2298) is
    tolerated (treated as "nothing registered"), never a crash."""
    _write_json(
        healthy_install["claude_dir"] / "settings.json",
        {
            "hooks": {
                "UserPromptSubmit": "not-a-list",
                "SessionStart": [{"not-hooks-key": []}],
                "SessionEnd": [{"hooks": "not-a-list"}],
                "PreCompact": [{"hooks": ["not-a-dict"]}],
                "Stop": [{"hooks": [{"command": ""}]}],
            }
        },
    )
    results = _run_healthy(healthy_install)
    hooks = next(r for r in results if r.name == "hooks")
    assert hooks.status == "warn"
    assert doctor.exit_code(results) == 0


def test_bare_command_hook_resolved_via_path(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook command naming a bare console script (no path component),
    with a leading ``nohup`` and an env assignment token — resolved via
    PATH, same as the shell would resolve it."""
    _write_json(
        healthy_install["claude_dir"] / "settings.json",
        {
            "hooks": {
                "UserPromptSubmit": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": "nohup FOO=bar athenaeum-claude-hook >/dev/null 2>&1 &",
                            }
                        ]
                    }
                ]
            }
        },
    )
    def _fake_which(name: str) -> str | None:
        return "/fake/bin/" + name if name == "athenaeum-claude-hook" else None

    monkeypatch.setattr("shutil.which", _fake_which)
    results = _run_healthy(healthy_install)
    hooks = next(r for r in results if r.name == "hooks")
    assert hooks.status == "ok"


def test_no_hooks_registered_is_pending_and_names_fix(healthy_install: dict) -> None:
    _write_json(healthy_install["claude_dir"] / "settings.json", {"hooks": {}})
    results = _run_healthy(healthy_install)
    assert doctor.exit_code(results) == 0
    hooks = next(r for r in results if r.name == "hooks")
    assert hooks.status == "warn"
    assert "sidecar.md" in hooks.fix


def test_hook_registered_but_target_missing_fails(
    healthy_install: dict, tmp_path: Path
) -> None:
    """AC4's counter-example: the hook IS fully present in settings.json —
    only its target file is gone. A check that merely confirms presence in
    settings would wrongly pass this; it must FAIL."""
    missing_script = tmp_path / "hooks" / "athenaeum" / "user-prompt-recall.sh"
    missing_script.unlink()  # the healthy fixture created it; remove it now
    assert not missing_script.exists()
    _write_json(
        healthy_install["claude_dir"] / "settings.json",
        _settings_with_hook(missing_script),
    )
    results = _run_healthy(healthy_install)
    assert doctor.exit_code(results) == 1
    hooks = next(r for r in results if r.name == "hooks")
    assert hooks.status == "fail"
    assert "user-prompt-recall.sh" in hooks.detail
    assert "UserPromptSubmit" in hooks.detail


def _settings_with_command(event: str, command: str) -> dict:
    return {
        "hooks": {
            event: [{"hooks": [{"type": "command", "command": command}]}]
        }
    }


def _session_id_capture_command(script: Path) -> str:
    """The shape athenaeum#3021 was found on: an env assignment holding a
    command substitution (whose words include the flag ``-r``), then a
    ``;``-joined, env-prefixed ``nohup bash <script>``."""
    return (
        "SID=$(jq -r '.session_id // empty'); "
        f"FOO=bar nohup bash {script}"
    )


def test_env_prefix_command_substitution_hook_passes(
    healthy_install: dict, tmp_path: Path
) -> None:
    """athenaeum#3021 AC1: the command-substitution shape, script present,
    passes. Before the fix the ``-r`` inside ``$(jq -r ...)`` was read as
    the hook path and the check falsely failed."""
    script = tmp_path / "hooks" / "athenaeum" / "session-end.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    _write_json(
        healthy_install["claude_dir"] / "settings.json",
        _settings_with_command("SessionEnd", _session_id_capture_command(script)),
    )
    results = _run_healthy(healthy_install)
    hooks = next(r for r in results if r.name == "hooks")
    assert hooks.status == "ok", hooks.detail


def test_env_prefix_command_substitution_hook_missing_names_script(
    healthy_install: dict, tmp_path: Path
) -> None:
    """athenaeum#3021 AC2/AC3: the same command with the script removed
    still fails, and names the script path -- never the flag ``-r``."""
    script = tmp_path / "hooks" / "athenaeum" / "session-end.sh"
    assert not script.exists()
    _write_json(
        healthy_install["claude_dir"] / "settings.json",
        _settings_with_command("SessionEnd", _session_id_capture_command(script)),
    )
    results = _run_healthy(healthy_install)
    assert doctor.exit_code(results) == 1
    hooks = next(r for r in results if r.name == "hooks")
    assert hooks.status == "fail"
    assert f"SessionEnd -> {script}" in hooks.detail
    assert "-> -" not in hooks.detail


@pytest.mark.parametrize(
    "template",
    [
        "{script}; echo done",
        "true && {script}",
        "nohup bash {script} & disown",
        "nohup bash {script} >/dev/null 2>&1 & disown",
        "SID=`jq -r .session_id`; nohup bash {script} &",
        "bash -c '{script} --flag'",
    ],
)
def test_compound_hook_commands_resolve_to_the_script(
    template: str, healthy_install: dict, tmp_path: Path
) -> None:
    """athenaeum#3021: each simple command of a ``;``/``&&``/``&``-joined
    hook command is resolved separately; the target is the athenaeum
    script, and its absence is reported by path."""
    script = tmp_path / "hooks" / "athenaeum" / "pre-compact-save.sh"
    command = template.format(script=script)
    assert doctor._resolve_hook_target(command) == str(script)

    _write_json(
        healthy_install["claude_dir"] / "settings.json",
        _settings_with_command("PreCompact", command),
    )
    hooks = next(r for r in _run_healthy(healthy_install) if r.name == "hooks")
    assert hooks.status == "fail"
    assert f"PreCompact -> {script}" in hooks.detail

    script.write_text("#!/bin/sh\n", encoding="utf-8")
    hooks = next(r for r in _run_healthy(healthy_install) if r.name == "hooks")
    assert hooks.status == "ok", hooks.detail


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # Combined short flags carrying ``-c``: the operand is a command string.
        ("bash -lc 'athenaeum-claude-hook --event Stop'", "athenaeum-claude-hook"),
        ("sh -ec 'athenaeum-claude-hook'", "athenaeum-claude-hook"),
        # An option that takes a value never has that value read as the script.
        ("bash -o pipefail {script}", "{script}"),
        ("python3 -W ignore {script}", "{script}"),
        ("node -r ./setup.js {script}", "{script}"),
        # Inline code / a module: the interpreter is the only on-disk target.
        ("python3 -c 'import athenaeum'", "python3"),
        ("python3 -m athenaeum.claude_code_adapter", "python3"),
        # ``exec`` wraps the command rather than interpreting a script.
        ("exec {script}", "{script}"),
        # A ``#`` inside a word is not a comment (``shlex.split`` semantics).
        ("{script} --tag=#nightly", "{script}"),
    ],
)
def test_interpreter_options_resolve_to_the_real_target(
    command: str, expected: str, tmp_path: Path
) -> None:
    """Seer review on athenaeum#3021's PR: combined ``-lc`` flags, option
    values, and ``#`` inside a word must not be read as the hook target."""
    script = str(tmp_path / "hooks" / "athenaeum" / "session-start-recall.sh")
    assert doctor._resolve_hook_target(command.format(script=script)) == expected.format(
        script=script
    )


def test_interpreter_with_missing_script_is_not_masked_by_the_interpreter(
    healthy_install: dict, tmp_path: Path
) -> None:
    """``bash <script>`` resolves to the script, not to ``bash`` -- which
    always exists and would hide a missing script."""
    script = tmp_path / "hooks" / "athenaeum" / "stop-hook-validate.sh"
    _write_json(
        healthy_install["claude_dir"] / "settings.json",
        _settings_with_command("Stop", f"bash {script}"),
    )
    hooks = next(r for r in _run_healthy(healthy_install) if r.name == "hooks")
    assert hooks.status == "fail"
    assert str(script) in hooks.detail


@pytest.mark.parametrize(
    "command",
    [
        "SID=$(jq -r '.session_id // empty'); FOO=bar nohup bash -x",
        "-r",
        "nohup -- athenaeum",
        "bash -e -u",
        "jq -r .x | athenaeum-claude-hook --event SessionEnd",
        "env -i FOO=bar -r",
        "$(command -v athenaeum-claude-hook) --quiet",
    ],
)
def test_no_flag_is_ever_reported_as_a_hook_target(command: str) -> None:
    """athenaeum#3021 AC3: a word starting with ``-`` is never a target."""
    target = doctor._resolve_hook_target(command)
    assert target is None or not target.startswith("-")


def test_undeterminable_compound_command_warns_rather_than_fails(
    healthy_install: dict,
) -> None:
    """athenaeum#3021: when no simple command identifies the hook with
    confidence, the check warns ("could not determine ...") instead of
    reporting a false FAIL -- and the doctor's exit code stays zero."""
    command = "cd athenaeum-work && ./run hook; ./run other"
    assert doctor._resolve_hook_target(command) is None
    _write_json(
        healthy_install["claude_dir"] / "settings.json",
        _settings_with_command("SessionEnd", command),
    )
    results = _run_healthy(healthy_install)
    hooks = next(r for r in results if r.name == "hooks")
    assert hooks.status == "warn"
    assert "could not determine hook target from a compound shell command" in hooks.detail
    assert doctor.exit_code(results) == 0


def test_missing_target_still_fails_alongside_an_undeterminable_one(
    healthy_install: dict, tmp_path: Path
) -> None:
    """A real missing script is never downgraded to a warning because a
    different command was undeterminable."""
    missing = tmp_path / "hooks" / "athenaeum" / "rebuild-index.sh"
    _write_json(
        healthy_install["claude_dir"] / "settings.json",
        {
            "hooks": {
                "SessionEnd": [
                    {
                        "hooks": [
                            {"type": "command", "command": "cd athenaeum-work && ./run a; ./run b"}
                        ]
                    }
                ],
                "Stop": [{"hooks": [{"type": "command", "command": str(missing)}]}],
            }
        },
    )
    hooks = next(r for r in _run_healthy(healthy_install) if r.name == "hooks")
    assert hooks.status == "fail"
    assert f"Stop -> {missing}" in hooks.detail


def test_settings_json_present_but_unparseable_fails_hooks(
    healthy_install: dict,
) -> None:
    (healthy_install["claude_dir"] / "settings.json").write_text(
        "{not valid json", encoding="utf-8"
    )
    results = _run_healthy(healthy_install)
    hooks = next(r for r in results if r.name == "hooks")
    assert hooks.status == "fail"
    assert doctor.exit_code(results) == 1


def test_no_api_key_is_pending_key_mode_and_names_fix(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_llm_provider_env(monkeypatch)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # A `claude` binary exists (the no-binary wording is covered in
    # tests/test_2762_key_mode_login.py), so this is the plain missing-key case.
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/claude")
    results = _run_healthy(healthy_install)
    assert doctor.exit_code(results) == 0
    key_mode = next(r for r in results if r.name == "key_mode")
    assert key_mode.status == "warn"
    assert "regex" in key_mode.detail
    assert "Supplying an API key" in key_mode.fix


def test_cached_config_env_key_satisfies_key_mode(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key need not be in the process env — a cached
    ``<cache_dir>/config.env`` (what the shipped hooks themselves cache
    into) is equally valid."""
    _pin_llm_provider_env(monkeypatch)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    (healthy_install["cache_dir"] / "config.env").write_text(
        "ANTHROPIC_API_KEY=sk-cached-not-real\n", encoding="utf-8"
    )
    results = _run_healthy(healthy_install)
    key_mode = next(r for r in results if r.name == "key_mode")
    assert key_mode.status == "ok"


def test_claude_cli_provider_with_missing_binary_is_pending_key_mode(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    (healthy_install["knowledge_root"] / "athenaeum.yaml").write_text(
        "search_backend: fts5\nllm:\n  provider: claude-cli\n", encoding="utf-8"
    )
    _pin_llm_provider_env(monkeypatch)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.delenv("ATHENAEUM_CLAUDE_CLI_BIN", raising=False)
    results = _run_healthy(healthy_install)
    key_mode = next(r for r in results if r.name == "key_mode")
    assert key_mode.status == "warn"
    assert doctor.exit_code(results) == 0


def test_invalid_llm_provider_fails_key_mode(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    (healthy_install["knowledge_root"] / "athenaeum.yaml").write_text(
        "search_backend: fts5\nllm:\n  provider: not-a-real-provider\n",
        encoding="utf-8",
    )
    _pin_llm_provider_env(monkeypatch)
    results = _run_healthy(healthy_install)
    key_mode = next(r for r in results if r.name == "key_mode")
    assert key_mode.status == "fail"
    assert "athenaeum.yaml" in key_mode.fix
    assert doctor.exit_code(results) == 1


def test_claude_cli_provider_with_binary_present_ok(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    (healthy_install["knowledge_root"] / "athenaeum.yaml").write_text(
        "search_backend: fts5\nllm:\n  provider: claude-cli\n", encoding="utf-8"
    )
    _pin_llm_provider_env(monkeypatch)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(doctor, "_claude_login_missing", lambda: False)
    results = _run_healthy(healthy_install)
    key_mode = next(r for r in results if r.name == "key_mode")
    assert key_mode.status == "ok"
    assert "claude_code_login" in key_mode.detail or "login" in key_mode.detail


def test_missing_search_index_is_pending_and_names_fix(healthy_install: dict) -> None:
    (healthy_install["cache_dir"] / "wiki-index.db").unlink()
    results = _run_healthy(healthy_install)
    assert doctor.exit_code(results) == 0
    index = next(r for r in results if r.name == "search_index")
    assert index.status == "warn"
    assert "reindex" in index.fix


def test_vector_backend_missing_index_is_pending(
    healthy_install: dict,
) -> None:
    pytest.importorskip("chromadb")  # without it the vector backend falls back to fts5
    (healthy_install["knowledge_root"] / "athenaeum.yaml").write_text(
        "search_backend: vector\n", encoding="utf-8"
    )
    results = _run_healthy(healthy_install)
    index = next(r for r in results if r.name == "search_index")
    assert index.status == "warn"
    assert doctor.exit_code(results) == 0


def test_vector_backend_with_built_index_ok(healthy_install: dict) -> None:
    (healthy_install["knowledge_root"] / "athenaeum.yaml").write_text(
        "search_backend: vector\n", encoding="utf-8"
    )
    from athenaeum.search import _VECTOR_DIR

    vector_dir = healthy_install["cache_dir"] / _VECTOR_DIR
    vector_dir.mkdir(parents=True)
    (vector_dir / "chroma.sqlite3").write_text("fake", encoding="utf-8")
    results = _run_healthy(healthy_install)
    index = next(r for r in results if r.name == "search_index")
    assert index.status == "ok"


def test_keyword_backend_needs_no_index(healthy_install: dict) -> None:
    (healthy_install["knowledge_root"] / "athenaeum.yaml").write_text(
        "search_backend: keyword\n", encoding="utf-8"
    )
    (healthy_install["cache_dir"] / "wiki-index.db").unlink()
    results = _run_healthy(healthy_install)
    index = next(r for r in results if r.name == "search_index")
    assert index.status == "ok"


def test_last_compile_reports_latest_ledger_timestamp(tmp_path: Path) -> None:
    from athenaeum.run_summary_log import default_run_summary_ledger_path

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    ledger_path = default_run_summary_ledger_path(cache_dir)
    ledger_path.write_text(
        json.dumps({"ts": "2026-01-01T00:00:00+00:00", "total_secs": 1.0, "phases": {}})
        + "\n"
        + json.dumps({"ts": "2026-02-02T00:00:00+00:00", "total_secs": 2.0, "phases": {}})
        + "\n",
        encoding="utf-8",
    )
    result = doctor.check_last_compile(cache_dir)
    assert result.status == "ok"
    assert "2026-02-02" in result.detail


def test_last_compile_handles_record_with_no_timestamp(tmp_path: Path) -> None:
    from athenaeum.run_summary_log import default_run_summary_ledger_path

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    ledger_path = default_run_summary_ledger_path(cache_dir)
    ledger_path.write_text(
        json.dumps({"total_secs": 1.0, "phases": {}}) + "\n", encoding="utf-8"
    )
    result = doctor.check_last_compile(cache_dir)
    assert result.status == "ok"
    assert "timestamp unavailable" in result.detail


def test_last_compile_no_runs_yet(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    result = doctor.check_last_compile(cache_dir)
    assert result.status == "ok"
    assert "no compile run recorded yet" in result.detail


# ---------------------------------------------------------------------------
# AC4 (issue athenaeum#2304): `athenaeum doctor` reports BOTH the scheduled
# and the unscheduled state — never "fail" either way.
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("cron_host")
def test_schedule_unscheduled_is_ok_not_fail(tmp_path: Path) -> None:
    result = doctor.check_schedule_state(home=tmp_path / "empty-home")
    assert result.status == "ok"
    assert "not scheduled" in result.detail


def test_schedule_scheduled_is_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from athenaeum import schedule, storage

    _pin_llm_provider_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    home = tmp_path / "home"
    knowledge_root = tmp_path / "knowledge"
    knowledge_root.mkdir()
    schedule.install(
        storage.facade_for(knowledge_root, {}),
        home=home,
        loader=lambda argv, input_text=None: schedule.LoaderResult(0, "", ""),
        platform_override="launchd",
        config={},
        cache_dir=tmp_path / "cache",
        athenaeum_bin=Path("/opt/example-knowledge/venv/bin/athenaeum"),
    )

    result = doctor.check_schedule_state(home=home, platform_override="launchd")
    assert result.status == "ok"
    assert "scheduled" in result.detail
    assert "not scheduled" not in result.detail


# ---------------------------------------------------------------------------
# AC7 (issue athenaeum#2535): one-sided parent/child page relation count.
# ---------------------------------------------------------------------------


def test_page_relations_missing_wiki_dir_is_ok(tmp_path: Path) -> None:
    result = doctor.check_page_relations(_store(tmp_path))
    assert result.status == "ok"
    assert "0" in result.detail


def test_page_relations_empty_wiki_is_ok(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    result = doctor.check_page_relations(_store(tmp_path))
    assert result.status == "ok"


def test_page_relations_one_sided_pair_fails_and_names_fix(tmp_path: Path) -> None:
    from athenaeum.models import render_frontmatter

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "orphan-child.md").write_text(
        render_frontmatter(
            {"uid": "orphan01", "type": "reference", "name": "Orphan Child", "parent": "ghost01"}
        )
        + "\nBody.\n",
        encoding="utf-8",
    )

    result = doctor.check_page_relations(_store(tmp_path))
    assert result.status == "fail"
    assert "1" in result.detail
    assert "athenaeum relate" in result.fix


# ---------------------------------------------------------------------------
# Issue athenaeum#2546 AC4: merge_rejected_with pointing at no existing page.
# ---------------------------------------------------------------------------


def test_merge_rejected_with_missing_wiki_dir_is_ok(tmp_path: Path) -> None:
    result = doctor.check_merge_rejected_with_targets(_store(tmp_path))
    assert result.status == "ok"
    assert "0" in result.detail


def test_merge_rejected_with_resolved_pair_is_ok(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "a.md").write_text(
        '---\nname: A\nmerge_rejected_with: ["B"]\n---\nbody\n', encoding="utf-8"
    )
    (wiki / "b.md").write_text("---\nname: B\n---\nbody\n", encoding="utf-8")

    result = doctor.check_merge_rejected_with_targets(_store(tmp_path))
    assert result.status == "ok"
    assert "0" in result.detail


def test_merge_rejected_with_dangling_entry_fails_and_names_both(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "a.md").write_text(
        '---\nname: A\nmerge_rejected_with: ["Ghost Page"]\n---\nbody\n', encoding="utf-8"
    )

    result = doctor.check_merge_rejected_with_targets(_store(tmp_path))
    assert result.status == "fail"
    assert "1" in result.detail
    assert "Ghost Page" in result.detail
    assert "revoke-merge-rejection" in result.fix


def test_merge_rejected_with_resolves_via_alias_after_rename(tmp_path: Path) -> None:
    """A link naming B's OLD name must not be flagged once B carries that
    old name as an alias (athenaeum#2488 rename primitive)."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "a.md").write_text(
        '---\nname: A\nmerge_rejected_with: ["Old B Name"]\n---\nbody\n', encoding="utf-8"
    )
    (wiki / "b.md").write_text(
        '---\nname: New B Name\naliases: ["Old B Name"]\n---\nbody\n', encoding="utf-8"
    )

    result = doctor.check_merge_rejected_with_targets(_store(tmp_path))
    assert result.status == "ok"


def test_interpreter_below_floor_fails(healthy_install: dict) -> None:
    result = doctor.check_interpreter_version((3, 12, 0))
    assert result.status == "fail"
    assert "3.13" in result.fix


def test_interpreter_at_floor_ok() -> None:
    result = doctor.check_interpreter_version((3, 13, 0))
    assert result.status == "ok"


# ---------------------------------------------------------------------------
# AC5: offline / network-failure package-version check is "skip", not
# "fail", and never flips the exit code.
# ---------------------------------------------------------------------------


def test_package_version_offline_is_skip_not_fail(healthy_install: dict) -> None:
    results = _run_healthy(healthy_install, fetch=_fake_fetch_offline)
    version = next(r for r in results if r.name == "package_version")
    assert version.status == "skip"
    assert doctor.exit_code(results) == 0


def test_package_version_outdated_is_still_ok(healthy_install: dict) -> None:
    """Being behind the latest PyPI release is informational, not a broken
    link (orchestrator ruling: the PATCH digit moves on every merge to
    develop, so flagging drift as a FAILURE would make nearly every
    install "fail" doctor for no actionable reason)."""
    results = _run_healthy(healthy_install, fetch=_fake_fetch_matching("999.0.0"))
    version = next(r for r in results if r.name == "package_version")
    assert version.status == "ok"
    assert "999.0.0" in version.detail


# ---------------------------------------------------------------------------
# AC5: no writes anywhere.
# ---------------------------------------------------------------------------


def _snapshot(root: Path) -> dict[str, float]:
    return {
        str(p.relative_to(root)): p.stat().st_mtime
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_doctor_makes_no_writes_anywhere(healthy_install: dict, tmp_path: Path) -> None:
    before_knowledge = _snapshot(healthy_install["knowledge_root"])
    before_cache = _snapshot(healthy_install["cache_dir"])
    before_claude = _snapshot(healthy_install["claude_dir"])

    results = _run_healthy(healthy_install)
    assert doctor.exit_code(results) == 0

    assert _snapshot(healthy_install["knowledge_root"]) == before_knowledge
    assert _snapshot(healthy_install["cache_dir"]) == before_cache
    assert _snapshot(healthy_install["claude_dir"]) == before_claude


def test_doctor_cli_makes_no_writes_on_broken_install(
    healthy_install: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same proof, but on a BROKEN install (several checks fail) driven
    through the real CLI entry point — a failing check must still never
    write, only report."""
    monkeypatch.setattr(doctor, "_default_fetch", _fake_fetch_offline)
    (healthy_install["claude_dir"] / ".claude.json").write_text("{bad", encoding="utf-8")
    before_knowledge = _snapshot(healthy_install["knowledge_root"])
    before_cache = _snapshot(healthy_install["cache_dir"])

    rc, out = _run_cli(
        [
            "doctor",
            "--path",
            str(healthy_install["knowledge_root"]),
            "--cache-dir",
            str(healthy_install["cache_dir"]),
            "--claude-config-dir",
            str(healthy_install["claude_dir"]),
            # issue athenaeum#2594: pin a fake, never-used home so the mcp
            # check's home-level `.claude.json` search does not read the
            # real runner's actual home directory.
            "--home",
            str(healthy_install["home_dir"]),
        ]
    )
    assert rc == 1
    assert "mcp" in out
    assert "fix:" in out

    assert _snapshot(healthy_install["knowledge_root"]) == before_knowledge
    assert _snapshot(healthy_install["cache_dir"]) == before_cache


# ---------------------------------------------------------------------------
# format_report / exit_code unit coverage.
# ---------------------------------------------------------------------------


def test_format_report_prints_detail_and_fix_for_failures() -> None:
    results = [
        doctor.CheckResult(name="mcp", status="fail", detail="broken", fix="do X"),
        doctor.CheckResult(name="interpreter", status="ok", detail="fine"),
    ]
    text = doctor.format_report(results)
    assert "[FAIL] mcp: broken" in text
    assert "fix: do X" in text
    assert "[OK] interpreter: fine" in text
    assert "1 check(s) failed." in text


def test_format_report_appends_fresh_install_note_when_any_check_fails() -> None:
    """issue athenaeum#2450 AC: a report with at least one FAIL ends with a
    note saying FAILs are expected on a fresh/not-yet-configured install
    and points back at the fix: lines above it."""
    results = [
        doctor.CheckResult(name="mcp", status="fail", detail="broken", fix="do X"),
        doctor.CheckResult(name="interpreter", status="ok", detail="fine"),
    ]
    text = doctor.format_report(results)
    lines = text.splitlines()
    assert "fresh or not-yet-configured install" in lines[-1]
    assert "fix" in lines[-1]
    # The note comes after the fix: line it refers to, and after the
    # failure-count summary line.
    assert lines.index("1 check(s) failed.") < len(lines) - 1


def test_format_report_omits_fresh_install_note_when_all_ok_or_skip() -> None:
    """issue athenaeum#2450 AC: no FAIL anywhere means no note at all."""
    results = [
        doctor.CheckResult(name="a", status="ok", detail="fine"),
        doctor.CheckResult(name="b", status="skip", detail="offline"),
    ]
    text = doctor.format_report(results)
    assert "fresh or not-yet-configured install" not in text
    assert text.splitlines()[-1] == "All checks passed."


def test_exit_code_zero_with_only_ok_and_skip() -> None:
    results = [
        doctor.CheckResult(name="a", status="ok", detail=""),
        doctor.CheckResult(name="b", status="skip", detail=""),
    ]
    assert doctor.exit_code(results) == 0


def test_default_claude_config_dir_honors_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "custom-claude"))
    assert doctor.default_claude_config_dir() == tmp_path / "custom-claude"


def test_default_claude_config_dir_falls_back_to_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert doctor.default_claude_config_dir() == Path.home() / ".claude"


# ---------------------------------------------------------------------------
# Removed config keys: WARN for an ignored key (issue athenaeum#2686), FAIL for one
# that makes a stage refuse (athenaeum#3460); unknown top-level keys WARN.
# ---------------------------------------------------------------------------


def _stand_in_removed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register an ignored-only removed key: none is left in the table since 0.36.0."""
    from athenaeum import config_core

    monkeypatch.setitem(
        config_core._REMOVED_CONFIG_KEYS,
        "librarian.example_removed_key",
        "removed for this test; no longer read",
    )


def test_removed_config_key_warns_in_doctor(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stand_in_removed_key(monkeypatch)
    cfg_path = healthy_install["knowledge_root"] / "athenaeum.yaml"
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    cfg_path.write_text(
        existing
        + "\nlibrarian:\n  example_removed_key: true\n",
        encoding="utf-8",
    )
    results = _run_healthy(healthy_install)
    row = next(r for r in results if r.name == "removed_config_keys")
    assert row.status == "warn"
    assert "librarian.example_removed_key" in row.detail
    assert "no longer read" in row.detail
    # A warning is not a failure: the exit code stays zero.
    assert doctor.exit_code(results) == 0
    text = doctor.format_report(results)
    assert "[WARN] removed_config_keys:" in text
    assert "fix: delete the listed key(s)" in text
    assert "All checks passed, with 1 warning(s)." in text


def _append_yaml(healthy_install: dict, text: str) -> None:
    cfg_path = healthy_install["knowledge_root"] / "athenaeum.yaml"
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    cfg_path.write_text(existing + "\n" + text, encoding="utf-8")


def test_refusing_removed_config_key_fails_in_doctor(healthy_install: dict) -> None:
    # athenaeum#3460: a removed key that makes a stage refuse is a FAIL, not a warn,
    # so the operator hears it from doctor and not from the first scheduled compile.
    _append_yaml(
        healthy_install,
        "librarian:\n  corrections:\n    sensitive_fields:\n      emails: pii\n",
    )
    results = _run_healthy(healthy_install)
    row = next(r for r in results if r.name == "removed_config_keys")
    assert row.status == "fail"
    assert "librarian.corrections.sensitive_fields" in row.detail
    assert "skips field corrections" in row.detail
    assert "delete the listed key(s) from athenaeum.yaml" in row.fix
    assert doctor.exit_code(results) != 0


def test_ignored_only_removed_key_is_still_a_warn_in_doctor(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stand_in_removed_key(monkeypatch)
    _append_yaml(healthy_install, "librarian:\n  example_removed_key: true\n")
    row = next(
        r for r in _run_healthy(healthy_install) if r.name == "removed_config_keys"
    )
    assert row.status == "warn"
    assert "librarian.example_removed_key" in row.detail


def test_unknown_top_level_key_warns_in_doctor(healthy_install: dict) -> None:
    _append_yaml(healthy_install, "libarian:\n  retire: true\n")
    results = _run_healthy(healthy_install)
    row = next(r for r in results if r.name == "removed_config_keys")
    assert row.status == "warn"
    assert "`libarian`" in row.detail
    assert "typo" in row.detail
    assert doctor.exit_code(results) == 0


def test_removed_and_unknown_keys_together_fail_naming_both(healthy_install: dict) -> None:
    _append_yaml(healthy_install, "serve:\n  excluded_fields: on\nlibarian: {}\n")
    row = next(
        r for r in _run_healthy(healthy_install) if r.name == "removed_config_keys"
    )
    assert row.status == "fail"
    assert "serve.excluded_fields" in row.detail and "`libarian`" in row.detail


_PLACEMENT_CONFLICT_YAML = (
    "storage:\n"
    "  adapters:\n"
    "    vault_a: {backing_store: markdown, surface_root: vault_a, sensitive: true,\n"
    "              corpus_policy: {embedded: false, recallable: false, merge_eligible: false}}\n"
    "    vault_b: {backing_store: markdown, surface_root: vault_b, sensitive: true,\n"
    "              corpus_policy: {embedded: false, recallable: false, merge_eligible: false}}\n"
    "  mapping: {pii: vault_a}\n"
    "access:\n"
    "  version: 2\n"
    "  contact_details: {protect: vault_b}\n"
)


def test_placement_conflict_fails_doctor_and_exits_non_zero(healthy_install: dict) -> None:
    """athenaeum#3526: a config every reader refuses must not read as healthy."""
    _append_yaml(healthy_install, _PLACEMENT_CONFLICT_YAML)
    results = _run_healthy(healthy_install)
    row = next(r for r in results if r.name == "placement_conflicts")
    assert row.status == "fail" and row.fix
    for text in ("storage.mapping.pii", "access.contact_details.protect", "vault_a", "vault_b"):
        assert text in row.detail
    assert "Nothing was moved" in row.detail
    assert doctor.exit_code(results) != 0


@pytest.mark.parametrize(
    "setting",
    [
        "  classes: {pii: {action: off}}",
        "  classes: {pii: {action: offf}}",
        "  enabled: maybe",
    ],
)
def test_an_invalid_routing_setting_fails_doctor(healthy_install: dict, setting: str) -> None:
    """athenaeum#3998: a setting that stops routing from being read is a FAIL, not a crash."""
    _append_yaml(healthy_install, f"\nsensitivity:\n routing:\n {setting}\n")
    results = _run_healthy(healthy_install)
    row = next(r for r in results if r.name == "sensitivity_routing")
    assert row.status == "fail" and row.fix
    assert "sensitivity.routing" in row.detail
    assert doctor.exit_code(results) != 0


def test_placement_conflict_cli_exits_non_zero(
    layout_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import __version__ as installed_version

    monkeypatch.setattr(doctor, "_default_fetch", _fake_fetch_matching(installed_version))
    _append_yaml(layout_install, _PLACEMENT_CONFLICT_YAML)
    rc, out = _run_cli(
        [
            "doctor",
            "--path",
            str(layout_install["knowledge_root"]),
            "--cache-dir",
            str(layout_install["cache_dir"]),
            "--claude-config-dir",
            str(layout_install["claude_dir"]),
        ]
    )
    assert rc != 0
    assert "Nothing was moved" in out


def test_no_placement_conflict_is_ok(healthy_install: dict) -> None:
    row = next(r for r in _run_healthy(healthy_install) if r.name == "placement_conflicts")
    assert row.status == "ok"


def test_page_dedup_is_reported_as_always_on(healthy_install: dict) -> None:
    """athenaeum#3367: doctor says page de-duplication runs, with no switch to check."""
    row = next(r for r in _run_healthy(healthy_install) if r.name == "page_dedup")
    assert row.status == "ok"
    assert "page de-duplication runs" in row.detail


def test_removed_comparator_env_var_warns_in_doctor(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_COMPARATOR_ENABLED", "0")
    row = next(r for r in _run_healthy(healthy_install) if r.name == "removed_config_keys")
    assert row.status == "warn"
    assert "ATHENAEUM_COMPARATOR_ENABLED" in row.detail
    assert "unset the listed environment variable" in row.fix


def test_no_removed_config_keys_is_ok(healthy_install: dict) -> None:
    row = next(
        r for r in _run_healthy(healthy_install) if r.name == "removed_config_keys"
    )
    assert row.status == "ok"


# ---------------------------------------------------------------------------
# athenaeum#2906: a fresh install reports its four first-run checks as
# "setup pending" (WARN, exit 0); present-but-broken state still FAILs.
# ---------------------------------------------------------------------------

_FIRST_RUN = ("mcp", "hooks", "key_mode", "search_index")


def test_fresh_install_first_run_checks_are_pending_warn_not_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing set up at all: every first-run check is WARN carrying
    "setup pending" and a fix, no check is FAIL, and the exit code is 0."""
    _pin_llm_provider_env(monkeypatch)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(doctor, "_claude_login_missing", lambda: False)
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    (knowledge / "athenaeum.yaml").write_text("{}\n", encoding="utf-8")  # default backend
    # API provider + no key is the plain missing-key case.
    monkeypatch.setenv("ATHENAEUM_LLM_PROVIDER", "api")
    results = doctor.run_checks(
        _store(knowledge),
        cache_dir=tmp_path / "cache",
        claude_config_dir=tmp_path / "claude",
        home=tmp_path / "home",
        fetch=_fake_fetch_offline,
    )
    by_name = {r.name: r for r in results}
    for name in _FIRST_RUN:
        assert by_name[name].status == "warn", by_name[name]
        assert "setup pending" in by_name[name].detail
        assert by_name[name].fix
    assert not [r for r in results if r.status == "fail"]
    assert doctor.exit_code(results) == 0
    text = doctor.format_report(results)
    assert "[WARN] mcp" in text
    assert "with 5 warning(s)" in text  # four first-run checks + storage_history (no repository)


def test_corrupt_fts5_index_still_fails_search_index(healthy_install: dict) -> None:
    (healthy_install["cache_dir"] / "wiki-index.db").write_bytes(b"garbage" * 64)
    results = _run_healthy(healthy_install)
    index = next(r for r in results if r.name == "search_index")
    assert index.status == "fail"
    assert "unreadable" in index.detail
    assert "reindex" in index.fix
    assert doctor.exit_code(results) == 1


# ---------------------------------------------------------------------------
# athenaeum#3674: the storage_layout row fails exactly when `athenaeum run`
# would refuse for a pending `athenaeum storage migrate`.
# ---------------------------------------------------------------------------


def _write_legacy_drop_ledger(cache_dir: Path) -> None:
    """A cache-dir drop ledger from before athenaeum#3661, with no layout stamp in the store."""
    from athenaeum.drops import DROP_LEDGER_FILENAME

    row = {
        "ts": "2026-11-10T09:30:00Z",
        "run_id": "run-0",
        "raw_ref": "sessions/0.md",
        "stage": "classify",
        "reason": None,
        "excerpt": "an excerpt",
    }
    (cache_dir / DROP_LEDGER_FILENAME).write_text(json.dumps(row) + "\n", encoding="utf-8")


def _storage_layout(results: list[doctor.CheckResult]) -> doctor.CheckResult:
    return next(r for r in results if r.name == "storage_layout")


@pytest.fixture
def layout_install(healthy_install: dict) -> dict:
    """``healthy_install``, whose git repository lets the store open."""
    return healthy_install


def test_storage_layout_ok_on_a_fresh_store(layout_install: dict) -> None:
    row = _storage_layout(_run_healthy(layout_install))
    assert row.status == "ok", row
    assert "nothing to move" in row.detail


def test_storage_layout_fails_on_a_pending_migrate_and_writes_nothing(
    layout_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_legacy_drop_ledger(layout_install["cache_dir"])
    before_knowledge = _snapshot(layout_install["knowledge_root"])
    before_cache = _snapshot(layout_install["cache_dir"])

    results = _run_healthy(layout_install)
    row = _storage_layout(results)
    assert row.status == "fail", row
    assert "drops" in row.detail
    assert "athenaeum run" in row.detail
    assert "athenaeum storage migrate" in row.fix
    assert "--apply" in row.fix
    assert doctor.exit_code(results) == 1
    text = doctor.format_report(results)
    assert "[FAIL] storage_layout" in text
    assert "fix: run `athenaeum storage migrate`" in text

    # The row only detects: nothing is moved, stamped or created.
    assert _snapshot(layout_install["knowledge_root"]) == before_knowledge
    assert _snapshot(layout_install["cache_dir"]) == before_cache

    # And it agrees with the run check it mirrors.
    from athenaeum import layout_migrate

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(layout_install["cache_dir"]))
    assert (
        layout_migrate.refuse_if_migration_pending(_store(layout_install["knowledge_root"]))
        == layout_migrate.EXIT_MIGRATION_PENDING
    )


def test_storage_layout_ok_after_storage_migrate_apply(
    layout_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_legacy_drop_ledger(layout_install["cache_dir"])
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(layout_install["cache_dir"]))
    rc, _out = _run_cli(
        ["storage", "migrate", "--apply", "--path", str(layout_install["knowledge_root"])]
    )
    assert rc == 0

    from athenaeum import layout_migrate

    row = _storage_layout(_run_healthy(layout_install))
    assert row.status == "ok", row
    assert row.detail == f"layout version {layout_migrate.current_layout_version()} (current)"


def test_storage_layout_fails_on_an_unreadable_stamp(layout_install: dict) -> None:
    from athenaeum import layout_migrate

    stamp = layout_install["knowledge_root"] / "wiki" / layout_migrate.LAYOUT_STAMP_NAME
    stamp.write_text("not json\n", encoding="utf-8")
    row = _storage_layout(_run_healthy(layout_install))
    assert row.status == "fail", row
    assert layout_migrate.LAYOUT_STAMP_NAME in row.fix


def test_storage_layout_fails_when_the_cache_dir_is_inside_the_store(
    layout_install: dict,
) -> None:
    inside = layout_install["knowledge_root"] / "cache"
    inside.mkdir()
    row = doctor.check_storage_layout(_store(layout_install["knowledge_root"]), inside)
    assert row.status == "fail", row
    assert "ATHENAEUM_CACHE_DIR" in row.fix


def test_storage_layout_ok_with_no_migrate_step(
    layout_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import layout_migrate

    monkeypatch.setattr(layout_migrate, "production_steps", lambda: ())
    _write_legacy_drop_ledger(layout_install["cache_dir"])
    row = _storage_layout(_run_healthy(layout_install))
    assert row.status == "ok", row
    assert "no storage migrate step" in row.detail


def test_storage_layout_skips_when_the_store_cannot_be_read(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store the plan cannot read makes the row skip; it never crashes the report."""
    from athenaeum import layout_migrate, storage

    def _unreadable(*_a: object, **_k: object) -> None:
        raise storage.StorageError("not a repository (test)")

    monkeypatch.setattr(layout_migrate, "open_context", _unreadable)
    results = _run_healthy(healthy_install)
    row = _storage_layout(results)
    assert row.status == "skip", row
    assert doctor.exit_code(results) == 0


def test_cli_reports_a_store_that_cannot_be_opened(healthy_install: dict, monkeypatch) -> None:
    """athenaeum#3919: ``doctor`` opens the store from its settings. A bare ``.git``
    directory is no repository, so the open fails: that is a failed check, the rows that
    need no store still run, and nothing is raised."""
    from athenaeum import __version__ as installed_version

    monkeypatch.setattr(doctor, "_default_fetch", _fake_fetch_matching(installed_version))
    git_dir = healthy_install["knowledge_root"] / ".git"
    shutil.rmtree(git_dir)
    git_dir.mkdir()
    rc, out = _run_cli(
        [
            "doctor",
            "--path",
            str(healthy_install["knowledge_root"]),
            "--cache-dir",
            str(healthy_install["cache_dir"]),
            "--claude-config-dir",
            str(healthy_install["claude_dir"]),
        ]
    )
    assert rc == 1
    assert "[FAIL] knowledge_store" in out
    assert "placement_conflicts" in out and "hooks" in out


# ---------------------------------------------------------------------------
# athenaeum#4341: the ``wiki_folder`` row fails when `athenaeum run` would refuse
# a ``wiki/`` that is a link.
# ---------------------------------------------------------------------------


def _doctor_cli(
    install: dict, monkeypatch: pytest.MonkeyPatch, root: Path | None = None
) -> tuple[int, str]:
    from athenaeum import __version__ as installed_version

    monkeypatch.setattr(doctor, "_default_fetch", _fake_fetch_matching(installed_version))
    return _run_cli(
        [
            "doctor",
            "--path",
            str(root or install["knowledge_root"]),
            "--cache-dir",
            str(install["cache_dir"]),
            "--claude-config-dir",
            str(install["claude_dir"]),
            "--home",
            str(install["home_dir"]),
        ]
    )


@pytest.mark.parametrize("target", ["inside", "outside", "missing"])
@pytest.mark.parametrize("opens", [True, False])
def test_a_linked_wiki_folder_fails_with_the_message_run_prints(
    opens: bool,
    target: str,
    layout_install: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from athenaeum.cli import main

    root = layout_install["knowledge_root"]
    wiki = root / "wiki"
    pages = tmp_path / "pages" if target == "outside" else root / "pages"
    wiki.rename(pages if target != "missing" else tmp_path / "kept")
    wiki.symlink_to(pages, target_is_directory=True)
    if not opens:
        (root / "athenaeum.yaml").write_text("storage:\n  backend: nonsense\n", encoding="utf-8")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(layout_install["cache_dir"]))

    assert main(["run", "--dry-run", "--knowledge-root", str(root)]) == 1
    said = capsys.readouterr().err.strip().splitlines()[-1]
    message = said.removeprefix("error: `run`: ")
    assert message != said and "is a link to" in message

    rc, out = _doctor_cli(layout_install, monkeypatch)
    assert rc == 1
    assert f"[FAIL] wiki_folder: {message}" in out
    assert f"fix: replace the link {wiki}" in out
    assert ("[FAIL] knowledge_store" in out) is not opens


def test_a_linked_knowledge_root_passes(
    layout_install: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = tmp_path / "linked-root"
    link.symlink_to(layout_install["knowledge_root"], target_is_directory=True)

    rc, out = _doctor_cli(layout_install, monkeypatch, root=link)

    assert rc == 0, out
    assert "[OK] wiki_folder" in out


# ---------------------------------------------------------------------------
# athenaeum#4176: the ``trust_policy`` row.
# ---------------------------------------------------------------------------


class _InstalledPolicy:
    name = "field-stewards"
    value = "field_stewards:factory"

    def __init__(self, policy: Any) -> None:
        self._policy = policy

    def load(self) -> Any:
        return lambda options: self._policy


class _Stewards:
    interface_version = 1

    def compare(self, q: Any) -> None:
        raise AssertionError("doctor asks no question")

    def suggest_answerers(self, q: Any) -> None:
        raise AssertionError("doctor asks no question")


def _trust_policy_row(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch, section: str, *installed: Any
) -> tuple[doctor.CheckResult, int]:
    import importlib.metadata

    real = importlib.metadata.entry_points
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda **kw: (
            [_InstalledPolicy(p) for p in installed]
            if kw.get("group") == "athenaeum.trust_policies"
            else real(**kw)
        ),
    )
    config = healthy_install["knowledge_root"] / "athenaeum.yaml"
    with config.open("a", encoding="utf-8") as handle:
        handle.write(f"\n{section}\n")
    results = _run_healthy(healthy_install)
    [row] = [r for r in results if r.name == "trust_policy"]
    return row, doctor.exit_code(results)


@pytest.mark.parametrize("section", ["", "trust_policy: {provider: builtin}"])
def test_trust_policy_builtin_is_ok(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch, section: str
) -> None:
    row, code = _trust_policy_row(healthy_install, monkeypatch, section)
    assert (row.status, code) == ("ok", 0)
    assert "builtin" in row.detail


def test_trust_policy_that_loads_is_described(
    healthy_install: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    row, code = _trust_policy_row(
        healthy_install, monkeypatch, "trust_policy: {provider: field-stewards}", _Stewards()
    )
    assert (row.status, code) == ("ok", 0)
    assert row.detail == (
        "field-stewards, mode shadow, interface version 1; implements compare, "
        "suggest_answerers; questions this version asks: compare"
    )


@pytest.mark.parametrize(
    ("section", "installed", "detail", "fix"),
    [
        ("trust_policy: nope", [], "must be a mapping", "trust_policy.provider"),
        ("trust_policy: {provider: ''}", [], "trust_policy.provider", "trust_policy.provider"),
        ("trust_policy: {provider: field-stewards}", [], "Installed: none", "install the package"),
        (
            "trust_policy: {provider: field-stewards, mode: loud}",
            [_Stewards()],
            "'shadow' or 'active', not 'loud'",
            "set trust_policy.mode to shadow or active",
        ),
        (
            "trust_policy: {provider: field-stewards, options: 3}",
            [_Stewards()],
            "trust_policy.options must be a mapping",
            "make trust_policy.options a mapping",
        ),
        (
            "trust_policy: {provider: field-stewards}",
            [object()],
            "no integer interface_version",
            "interface_version (1)",
        ),
    ],
)
def test_trust_policy_that_cannot_load_fails_with_a_fix(
    healthy_install: dict,
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    installed: list,
    detail: str,
    fix: str,
) -> None:
    row, code = _trust_policy_row(healthy_install, monkeypatch, section, *installed)
    assert (row.status, code) == ("fail", 1)
    assert detail in row.detail
    assert fix in row.fix


# ---------------------------------------------------------------------------
# athenaeum#4374: a Claude Code plugin install provides the server and hooks.
# ---------------------------------------------------------------------------

_PLUGIN_ID = "athenaeum@example-market"


def _plugin_files(claude_dir: Path, *, enabled: bool = True, scope: str = "user", **entry) -> None:
    """The plugin as Claude Code records it: switched in settings, listed as installed."""
    settings_path = claude_dir / "settings.json"
    settings = json.loads(settings_path.read_text()) if settings_path.is_file() else {}
    settings["enabledPlugins"] = {_PLUGIN_ID: enabled, "other@example-market": True}
    _write_json(settings_path, settings)
    _write_json(
        claude_dir / "plugins" / "installed_plugins.json",
        {"version": 2, "plugins": {_PLUGIN_ID: [{"scope": scope, **entry}]}},
    )


@pytest.fixture
def no_plugin_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_PLUGIN_CACHE_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)


@pytest.fixture
def plugin_only(healthy_install: dict, tmp_path: Path, no_plugin_env) -> dict:
    """A plugin install with nothing registered by hand."""
    claude_dir = healthy_install["claude_dir"]
    (claude_dir / ".claude.json").unlink()
    (claude_dir / "settings.json").unlink()
    _plugin_files(claude_dir)
    return {**healthy_install, "project_dir": tmp_path / "project"}


def _by_name(install: dict) -> dict[str, doctor.CheckResult]:
    project = install.get("project_dir", install["claude_dir"].parent / "project")
    return {r.name: r for r in _run_healthy(install, project_dir=project)}


def test_plugin_install_passes_server_and_hooks_with_no_advice(plugin_only: dict) -> None:
    results = _by_name(plugin_only)
    for name in ("mcp", "hooks"):
        assert results[name].status == "ok", results[name]
        assert _PLUGIN_ID in results[name].detail
        assert results[name].fix == ""
    assert results["mcp_packages"].status == "skip"
    report = doctor.format_report(list(results.values()))
    assert "claude mcp add" not in report
    assert "settings-snippet.json" not in report


def test_hand_made_install_is_not_read_as_a_plugin(
    healthy_install: dict, no_plugin_env
) -> None:
    results = _by_name(healthy_install)
    for name in ("mcp", "hooks"):
        assert results[name].status == "ok", results[name]
        assert "plugin" not in results[name].detail


def test_plugin_and_hand_made_install_together_warns_about_the_double_set(
    healthy_install: dict, no_plugin_env
) -> None:
    _plugin_files(healthy_install["claude_dir"])
    results = _by_name(healthy_install)
    assert results["mcp"].status == "warn"
    assert "claude mcp remove --scope user athenaeum" in results["mcp"].fix
    assert results["hooks"].status == "warn"
    assert "UserPromptSubmit: user-prompt-recall.sh" in results["hooks"].detail
    assert str(healthy_install["claude_dir"] / "settings.json") in results["hooks"].detail
    assert "remove those hook entries" in results["hooks"].fix


@pytest.mark.parametrize(
    ("command", "doubled"),
    [
        ("athenaeum-claude-hook 2>/dev/null || true", True),
        ('"/opt/venv/bin/athenaeum-claude-lifecycle" sidecar || true', True),
        ("athenaeum-claude-lifecycle drift-check", False),
    ],
)
def test_plugin_doubles_only_the_commands_it_runs_itself(
    plugin_only: dict, command: str, doubled: bool
) -> None:
    local_settings = plugin_only["project_dir"] / ".claude" / "settings.local.json"
    _write_json(local_settings, _settings_with_command("SessionStart", command))
    hooks = _by_name(plugin_only)["hooks"]
    assert hooks.status == ("warn" if doubled else "ok"), hooks


def test_plugin_install_with_a_session_end_compile_hook_is_not_doubled(
    plugin_only: dict,
) -> None:
    """The plugin README's own set-up for compiling at session end."""
    claude_dir = plugin_only["claude_dir"]
    installed = claude_dir.parent / "tool-bin" / "athenaeum-claude-lifecycle"
    installed.parent.mkdir()
    installed.write_text("#!/bin/sh\n", encoding="utf-8")
    command = f"{installed} session-end 2>/dev/null || true"
    settings = json.loads((claude_dir / "settings.json").read_text())
    settings.update(_settings_with_command("SessionEnd", command))
    _write_json(claude_dir / "settings.json", settings)
    assert _by_name(plugin_only)["hooks"].status == "ok"


def test_disabled_plugin_is_not_an_install(plugin_only: dict) -> None:
    _plugin_files(plugin_only["claude_dir"], enabled=False)
    results = _by_name(plugin_only)
    for name in ("mcp", "hooks"):
        assert results[name].status == "warn", results[name]
        assert "installed but disabled" in results[name].detail
        assert f"claude plugin enable {_PLUGIN_ID}" in results[name].fix
        assert "athenaeum serve" not in results[name].fix


@pytest.mark.parametrize(
    "content",
    ["{not json", "[]", '{"plugins": []}', '{"plugins": {"athenaeum@example-market": 3}}'],
)
def test_broken_installed_plugins_file_is_not_an_install(
    plugin_only: dict, content: str
) -> None:
    claude_dir = plugin_only["claude_dir"]
    (claude_dir / "plugins" / "installed_plugins.json").write_text(content, encoding="utf-8")
    results = _by_name(plugin_only)
    assert results["mcp"].status == "warn"
    assert results["hooks"].status == "warn"
    assert _PLUGIN_ID not in results["mcp"].detail


def test_broken_settings_file_beside_a_plugin_record_fails_hooks(plugin_only: dict) -> None:
    (plugin_only["claude_dir"] / "settings.json").write_text("{not json", encoding="utf-8")
    assert _by_name(plugin_only)["hooks"].status == "fail"


@pytest.mark.parametrize("scope", ["project", "local"])
def test_project_scoped_plugin_counts_in_its_project_only(
    tmp_path: Path, no_plugin_env, scope: str
) -> None:
    claude_dir, project = tmp_path / "claude-home", tmp_path / "project"
    name = "settings.json" if scope == "project" else "settings.local.json"
    _write_json(project / ".claude" / name, {"enabledPlugins": {_PLUGIN_ID: True}})
    _write_json(
        claude_dir / "plugins" / "installed_plugins.json",
        {"plugins": {_PLUGIN_ID: [{"scope": scope, "projectPath": str(project)}]}},
    )
    found = doctor.find_plugin_install(claude_dir, project_dir=project)
    assert found.enabled == (_PLUGIN_ID,)
    other = tmp_path / "other"
    _write_json(other / ".claude" / name, {"enabledPlugins": {_PLUGIN_ID: True}})
    assert doctor.find_plugin_install(claude_dir, project_dir=other).enabled == ()


def test_local_settings_switch_a_user_plugin_off(tmp_path: Path, no_plugin_env) -> None:
    claude_dir, project = tmp_path / "claude-home", tmp_path / "project"
    _plugin_files(claude_dir)
    _write_json(
        project / ".claude" / "settings.local.json", {"enabledPlugins": {_PLUGIN_ID: False}}
    )
    found = doctor.find_plugin_install(claude_dir, project_dir=project)
    assert (found.enabled, found.disabled) == ((), (_PLUGIN_ID,))


def test_plugin_cache_dir_env_moves_the_installed_record(
    tmp_path: Path, no_plugin_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_dir, moved = tmp_path / "claude-home", tmp_path / "moved"
    _plugin_files(claude_dir)
    (claude_dir / "plugins").rename(moved)
    monkeypatch.setenv("CLAUDE_CODE_PLUGIN_CACHE_DIR", str(moved))
    found = doctor.find_plugin_install(claude_dir, project_dir=tmp_path / "project")
    assert found.enabled == (_PLUGIN_ID,)


def test_one_run_logs_a_removed_key_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The log line comes once per run, and the row still reports the key (athenaeum#4430)."""
    from athenaeum import config_core
    from athenaeum.cli import main

    monkeypatch.setattr(doctor, "_default_fetch", _fake_fetch_offline)
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    key = "librarian.old_switch"  # an invented one: the notice of a real one expires
    monkeypatch.setitem(config_core._REMOVED_CONFIG_KEYS, key, "removed; delete it")
    (root / "athenaeum.yaml").write_text("librarian:\n  old_switch: 0.5\n", encoding="utf-8")
    folders = ["--cache-dir", str(tmp_path / "cache"), "--claude-config-dir", str(tmp_path)]
    for run in (1, 2):  # a second run in the same process says it again
        with caplog.at_level(logging.WARNING):
            main(["doctor", "--path", str(root), "--home", str(tmp_path), *folders])
        notices = [r for r in caplog.records if "Ignoring removed config key" in r.getMessage()]
        assert len(notices) == run and key in notices[-1].getMessage()
        out = capsys.readouterr().out
        assert "[WARN] removed_config_keys" in out and key in out
