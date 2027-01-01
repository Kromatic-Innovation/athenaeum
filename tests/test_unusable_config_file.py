# SPDX-License-Identifier: Apache-2.0
"""An ``athenaeum.yaml`` that is there but cannot be used stops a run, a commit and a
write to the store.

Read as "no settings", such a file turned off the hold on unscreened raw notes and sent
private records to ``wiki/``. Everything that only reads goes on with the defaults, as it
did, and now warns.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum import cli, librarian, storage
from athenaeum.config_core import ConfigFileError, UnusableConfig
from athenaeum.storage import facade_for, load_config, local, open_history_store
from athenaeum.storage.backends import git as git_backend
from athenaeum.storage.config_file import config_file_problem

ROUTED = """\
storage:
  mapping:
    pii: excluded
  routes:
    - sensitivity_class: pii
      to: [excluded]
sensitivity:
  routing:
    enabled: true
"""
SECRET = "do-not-print-me"
#: How the file is broken -> what the message must say.
BROKEN = {
    "yaml": f"storage:\n  mapping: [{SECRET}\n".encode(),
    "not-a-mapping": b"- one\n- two\n",
    "not-utf-8": b"storage: \xff\xfe\n",
    "impossible-date": b"since: 2026-13-45\n",
    "tag-bool": f"a: !!bool {SECRET}\n".encode(),
    "tag-timestamp": f"a: !!timestamp {SECRET}\n".encode(),
    "tag-int": b"a: !!int ''\n",
    "unreadable": None,
    "directory": None,
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def _store(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw" / "notes").mkdir(parents=True)
    (root / "wiki" / "a.md").write_text("---\nuid: a\nname: A\ntype: concept\n---\n")
    (root / "athenaeum.yaml").write_text(ROUTED)
    _git(tmp_path, "init", "-q", str(root))
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    return root


def _break(root: Path, how: str) -> None:
    path = root / "athenaeum.yaml"
    if how == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        path.chmod(0)
    elif how == "directory":
        path.unlink()
        path.mkdir()
    else:
        data = BROKEN[how]
        assert data is not None
        path.write_bytes(data)


def _state(root: Path) -> tuple[str, dict[str, bytes]]:
    files = {
        str(p.relative_to(root)): p.read_bytes()
        for d in ("wiki", "raw", "excluded")
        for p in (root / d).rglob("*")
        if p.is_file()
    }
    return _git(root, "rev-parse", "HEAD"), files


@pytest.fixture(params=sorted(BROKEN))
def broken(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: Any) -> Any:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    root = _store(tmp_path)
    (root / "raw" / "notes" / "new.md").write_text("Mail dana@example.org.\n")
    _break(root, request.param)
    yield root
    if (root / "athenaeum.yaml").is_file():
        (root / "athenaeum.yaml").chmod(0o644)


#: The cases that always stopped the command that read the file.
NEVER_READ = {"not-utf-8", "impossible-date", "tag-bool", "tag-timestamp", "tag-int"}


def test_loading_it_warns_and_marks_the_defaults(
    broken: Path, caplog: pytest.LogCaptureFixture, request: pytest.FixtureRequest
) -> None:
    how = request.node.callspec.params["broken"]
    if how in NEVER_READ:
        with pytest.raises(ConfigFileError) as caught:
            load_config(broken)
        said = str(caught.value)
    else:
        config = load_config(broken)
        assert isinstance(config, UnusableConfig) and config["search_backend"]
        said = caplog.text
    assert str(broken / "athenaeum.yaml") in said
    assert SECRET not in said


def test_a_yaml_error_names_the_line(tmp_path: Path) -> None:
    root = _store(tmp_path)
    (root / "athenaeum.yaml").write_text("storage:\n  history: git\n bad: [\n")
    assert "line 3" in (config_file_problem(root) or "")


@pytest.mark.parametrize("command", ["run", "ingest", "session-end"])
def test_a_compiling_command_stops_before_it_writes(
    broken: Path,
    command: str,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    request: pytest.FixtureRequest,
) -> None:
    before = _state(broken)
    try:
        code = cli.main([command, "--path", str(broken)])
    except ConfigFileError:  # pragma: no cover - a traceback is what must not happen
        pytest.fail("the command ended in a traceback")
    err = capsys.readouterr().err
    assert code == 1
    assert str(broken / "athenaeum.yaml") in err + caplog.text
    assert "Traceback" not in err
    assert SECRET not in err + caplog.text
    assert _state(broken) == before


def test_run_says_it_in_one_line(broken: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["run", "--path", str(broken)]) == 1
    (line,) = [x for x in capsys.readouterr().err.splitlines() if x.startswith("error:")]
    assert str(broken / "athenaeum.yaml") in line
    assert "Nothing was compiled, written or committed" in line


#: Commands that write in some form. They read on, but the store takes nothing from them.
WRITING_FORMS = {
    "axiom-demote": ["axiom", "demote", "--slug", "a", "--reason", "r", "--by", "me"],
    "axiom-promote": ["axiom", "promote", "--slug", "a", "--reason", "r", "--by", "me"],
    "description": ["description", "backfill", "--mechanical", "--apply"],
    "entity": ["entity", "rename", "--uid", "a", "--name", "B", "--apply"],
    "ingest-answers": ["ingest-answers"],
    "ingest-merges": ["ingest-merges"],
    "recover-parked": ["recover-parked", "restore", "--manifest", "MANIFEST", "--apply"],
    "schema": ["schema", "migrate", "--apply"],
    "storage-migrate": ["storage", "migrate", "--apply"],
}


@pytest.mark.parametrize("form", sorted(WRITING_FORMS))
def test_no_other_command_changes_the_store(broken: Path, form: str, tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text("[]")
    argv = [str(manifest) if word == "MANIFEST" else word for word in WRITING_FORMS[form]]
    before = _state(broken)
    try:
        cli.main([*argv, "--path", str(broken)])
    except ConfigFileError:
        pass  # refused: what matters here is that nothing changed
    assert _state(broken) == before


def test_a_run_started_in_process_fails(tmp_path: Path, monkeypatch: Any) -> None:
    """The store was opened while the file was good; the run reads it again."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    root = _store(tmp_path)
    store = facade_for(root)
    (root / "raw" / "notes" / "new.md").write_text("Mail dana@example.org.\n")
    _break(root, "yaml")
    before = _state(root)
    assert librarian.run(store) == 1
    assert _state(root) == before


def test_a_run_stops_when_a_pull_brings_a_broken_file(
    tmp_path: Path, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    root = _store(tmp_path)
    (root / "raw" / "notes" / "new.md").write_text("Mail dana@example.org.\n")
    state: list[Any] = []

    def pull(*_a: Any, **_k: Any) -> None:
        _break(root, "yaml")
        state.append(_state(root))

    monkeypatch.setattr(librarian, "_maybe_pull_before_run", pull)
    assert librarian.run(facade_for(root)) == 1
    assert "cannot be used" in caplog.text
    assert _state(root) == state[0]


def test_an_open_store_refuses_writes_and_still_reads(tmp_path: Path) -> None:
    root = _store(tmp_path)
    store = facade_for(root)
    _break(root, "yaml")
    page = root / "wiki" / "a.md"
    with pytest.raises(ConfigFileError):
        storage.write_file(page, b"changed")
    with pytest.raises(ConfigFileError):
        storage.write_file(root / "wiki" / "new.md", b"new")
    assert storage.read_file(page) is not None
    assert not (root / "wiki" / "new.md").exists()
    (root / "athenaeum.yaml").write_text(ROUTED)
    storage.write_file(page, b"changed")
    assert store.directory() == root


COMMITS = {
    "legacy store": lambda root: open_history_store({}, root).snapshot("x"),
    "repository": lambda root: storage.repository(root).snapshot("x"),
    "repository paths": lambda root: storage.repository(root).commit_paths(["wiki/a.md"], "x"),
    "repository remove": lambda root: storage.repository(root).remove_paths(["wiki/b.md"], "x"),
    "repository move": lambda root: storage.repository(root).move_path(
        root / "wiki" / "b.md", root / "wiki" / "c.md", "x"
    ),
    "commit_repo": lambda root: git_backend.commit_repo(root, "x"),
    "history": lambda root: git_backend.GitBackend.open(root).history.snapshot("x"),
}


@pytest.mark.parametrize("how", sorted(COMMITS))
def test_no_commit_is_made(tmp_path: Path, how: str) -> None:
    root = _store(tmp_path)
    (root / "wiki" / "b.md").write_text("b\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "b")
    (root / "wiki" / "a.md").write_text("changed\n")
    _break(root, "yaml")
    before = _state(root)
    with pytest.raises(ConfigFileError):
        COMMITS[how](root)
    assert _state(root) == before


def test_a_first_commit_is_not_made(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    (root / "athenaeum.yaml").write_text("a: [\n")
    _git(tmp_path, "init", "-q", str(root))
    with pytest.raises(ConfigFileError):
        git_backend.GitBackend.open(root).history.seed("first")


def test_a_commit_in_a_store_below_the_top_of_a_repository_is_not_made(tmp_path: Path) -> None:
    root = tmp_path / "repo" / "notes" / "knowledge"
    (root / "wiki").mkdir(parents=True)
    page = root / "wiki" / "a.md"
    page.write_text("a\n")
    _git(tmp_path, "init", "-q", str(tmp_path / "repo"))
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    page.write_text("changed\n")
    (root / "athenaeum.yaml").write_text("a: [\n")
    before = _git(root, "rev-parse", "HEAD")
    with pytest.raises(ConfigFileError):
        git_backend.commit_paths(root, [str(page)], "x")
    assert _git(root, "rev-parse", "HEAD") == before


def test_the_answer_is_about_the_text_that_was_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-saved file that is whole a moment later must not load as the defaults."""
    root = _store(tmp_path)
    path = root / "athenaeum.yaml"
    path.write_text("storage: [")
    real = local.read_config_checked

    def then_saved(at: Path) -> Any:
        read = real(at)
        path.write_text(ROUTED)
        return read

    monkeypatch.setattr(local, "read_config_checked", then_saved)
    first = load_config(root)
    assert isinstance(first, UnusableConfig)
    second = load_config(root)
    assert not isinstance(second, UnusableConfig)
    assert second["storage"]["mapping"] == {"pii": "excluded"}


def test_a_read_that_failed_once_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)

    with monkeypatch.context() as patched:
        patched.setattr(local, "read_config_checked", lambda _at: (None, "it cannot be read"))
        assert "cannot be read" in (config_file_problem(root) or "")
    assert config_file_problem(root) is None


def test_remember_answers_with_an_error_and_writes_nothing(tmp_path: Path) -> None:
    pytest.importorskip("fastmcp")
    import asyncio

    from athenaeum.mcp_server import create_server

    broken = _store(tmp_path)
    _break(broken, "yaml")
    server = create_server(facade_for(broken, load_config(broken)))
    before = _state(broken)

    async def _call() -> Any:
        return (await server.get_tool("remember")).fn(content="Dana likes tea.", source="user")

    try:
        answer = str(asyncio.run(_call()))
    except Exception as exc:  # noqa: BLE001 - what matters is what it says
        answer = str(exc)
    assert "athenaeum.yaml" in answer
    assert _state(broken) == before


def test_a_missing_or_empty_file_is_no_problem(tmp_path: Path) -> None:
    assert config_file_problem(tmp_path) is None
    (tmp_path / "athenaeum.yaml").write_text("")
    assert config_file_problem(tmp_path) is None
    load_config(tmp_path)


@pytest.mark.parametrize("handed_in", [True, False])
def test_a_server_never_writes_with_the_stand_in_settings(
    tmp_path: Path, handed_in: bool
) -> None:
    """The file is repaired while the server runs: it still holds the defaults."""
    pytest.importorskip("fastmcp")
    import asyncio

    from athenaeum.mcp_server import create_server

    root = _store(tmp_path)
    _break(root, "yaml")
    config = load_config(root)
    server = create_server(facade_for(root, config), config=config if handed_in else None)
    (root / "athenaeum.yaml").write_text(ROUTED)
    before = _state(root)

    async def _call() -> Any:
        return (await server.get_tool("remember")).fn(content="Dana likes tea.", source="user")

    try:
        answer = str(asyncio.run(_call()))
    except Exception as exc:  # noqa: BLE001 - what matters is what it says
        answer = str(exc)
    assert "start it again" in answer
    assert _state(root) == before


SERVED = """\
serve:
  transport: http
  profile: remote
  auth: {issuer: "https://issuer.example.org", resource: "https://kb.example.org/mcp"}
access:
  version: 2
  operator: person:ada
  stores: {main: {location: wiki-markdown-embedded}}
  grants: [{to: owner, rights: [read], on: main}]
"""


def _serve(root: Path, monkeypatch: pytest.MonkeyPatch, *argv: str) -> tuple[int, list[str]]:
    """The exit code of ``serve`` and what it started or bound; nothing real is opened."""
    import socket

    from athenaeum import mcp_server

    did: list[str] = []

    class _Server:
        def run(self, *_a: Any, **_k: Any) -> None:
            did.append("run")

    def create(*_a: Any, **_k: Any) -> _Server:
        did.append("create")
        return _Server()

    monkeypatch.setattr(mcp_server, "create_server", create)
    monkeypatch.setattr(socket.socket, "bind", lambda *_a: did.append("bind"))
    return cli.main(["serve", "--path", str(root), *argv]), did


@pytest.mark.parametrize("how", sorted(BROKEN))
@pytest.mark.parametrize("asked", ["flag", "environment"])
def test_serve_over_http_does_not_start(
    tmp_path: Path, how: str, asked: str, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """The issuer, the access policy and the profile are in the file nobody can read."""
    pytest.importorskip("fastmcp")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _store(tmp_path)
    path = root / "athenaeum.yaml"
    path.write_text(SERVED)
    if how == "yaml":
        path.write_text(SERVED + "bad: [\n")
    elif how == "not-a-mapping":
        path.write_text("".join(f"- {line!r}\n" for line in SERVED.splitlines()))
    else:
        _break(root, how)
    argv = ["--transport", "http"] if asked == "flag" else []
    if asked == "environment":
        monkeypatch.setenv("ATHENAEUM_SERVE_TRANSPORT", "http")
    code, did = _serve(root, monkeypatch, *argv)
    if how == "unreadable":
        path.chmod(0o644)
    err = capsys.readouterr().err
    assert (code, did) == (1, [])
    (line,) = [x for x in err.splitlines() if x.startswith("error:")]
    assert f"{path} cannot be used" in line
    assert "Traceback" not in err


def test_serve_over_stdio_still_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("fastmcp")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _store(tmp_path)
    _break(root, "yaml")
    assert _serve(root, monkeypatch, "--transport", "stdio") == (0, ["create", "run"])


@pytest.mark.parametrize("form", ["description", "recover-parked"])
def test_an_apply_that_can_write_nothing_fails(
    broken: Path, form: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text("[]")
    argv = [str(manifest) if word == "MANIFEST" else word for word in WRITING_FORMS[form]]
    before = _state(broken)
    assert cli.main([*argv, "--path", str(broken)]) == 1
    assert str(broken / "athenaeum.yaml") in capsys.readouterr().err
    assert _state(broken) == before


def test_doctor_fails_and_names_the_file(broken: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["doctor", "--path", str(broken)]) == 1
    out = capsys.readouterr().out
    assert any(
        line.startswith("[FAIL]") and f"{broken / 'athenaeum.yaml'} cannot be used" in line
        for line in out.splitlines()
    ), out
    assert SECRET not in out


def test_the_session_start_hook_says_the_file_is_unusable(
    broken: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import json

    from athenaeum import claude_code_lifecycle

    monkeypatch.setenv("KNOWLEDGE_ROOT", str(broken))
    # A real rebuild would outlive the test.
    monkeypatch.setattr(claude_code_lifecycle, "spawn_rebuild", lambda *_a: None)
    monkeypatch.setattr("sys.stdin", io.StringIO('{"source": "startup"}'))
    assert claude_code_lifecycle.main(["index-check"]) == 0
    out = capsys.readouterr().out
    assert str(broken / "athenaeum.yaml") in json.loads(out)["systemMessage"]
    assert SECRET not in out


def test_the_hooks_do_not_fail_a_session(
    broken: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    from athenaeum import claude_code_adapter, claude_code_lifecycle

    monkeypatch.setenv("KNOWLEDGE_ROOT", str(broken))
    monkeypatch.setattr(claude_code_lifecycle, "spawn_rebuild", lambda *_a: None)
    event = '{"hook_event_name": "SessionStart", "session_id": "s", "prompt": "hello there"}'
    before = _state(broken)
    monkeypatch.setattr("sys.stdin", io.StringIO(event))
    assert claude_code_adapter.main(["--session-start"]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO(event))
    assert claude_code_adapter.main([]) == 0
    for hook in ("index-check", "drift-check", "sidecar", "precompact"):
        monkeypatch.setattr("sys.stdin", io.StringIO(event))
        assert claude_code_lifecycle.main([hook]) == 0
    assert _state(broken) == before


@pytest.mark.parametrize("how", ["tag-bool", "tag-timestamp", "tag-int"])
def test_doctor_and_a_session_start_say_it_without_the_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    import io

    from athenaeum import claude_code_adapter

    root = _store(tmp_path)
    _break(root, how)
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(root))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    cli.main(["doctor", "--path", str(root)])
    monkeypatch.setattr("sys.stdin", io.StringIO('{"hook_event_name": "SessionStart"}'))
    claude_code_adapter.main(None)
    said = "".join(capsys.readouterr())
    assert said.count("a value in it cannot be read") >= 2 and SECRET not in said
