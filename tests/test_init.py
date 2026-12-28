"""Tests for ``athenaeum init`` command and ``init_knowledge_dir``."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.init import _INDEX_CONTENT, _SCHEMA_FILES, _SUBDIRS, init_knowledge_dir


def test_fresh_init_creates_dirs(tmp_path: Path) -> None:
    """A fresh init creates all expected subdirectories."""
    target = tmp_path / "knowledge"
    init_knowledge_dir(target)

    for subdir in _SUBDIRS:
        assert (target / subdir).is_dir(), f"missing subdir: {subdir}"


def test_fresh_init_creates_schema_files(tmp_path: Path) -> None:
    """Schema files are copied into wiki/_schema/."""
    target = tmp_path / "knowledge"
    init_knowledge_dir(target)

    schema_dir = target / "wiki" / "_schema"
    for fname in _SCHEMA_FILES:
        f = schema_dir / fname
        assert f.is_file(), f"missing schema file: {fname}"
        assert f.read_text(encoding="utf-8").strip(), f"schema file is empty: {fname}"


def test_fresh_init_creates_index(tmp_path: Path) -> None:
    """wiki/_index.md is created with default content."""
    target = tmp_path / "knowledge"
    init_knowledge_dir(target)

    index = target / "wiki" / "_index.md"
    assert index.is_file()
    assert index.read_text(encoding="utf-8") == _INDEX_CONTENT


def test_fresh_init_creates_git_repo(tmp_path: Path) -> None:
    """A git repo is initialized with an initial commit."""
    target = tmp_path / "knowledge"
    init_knowledge_dir(target)

    assert (target / ".git").is_dir()

    import subprocess

    result = subprocess.run(
        ["git", "log", "--oneline"],
        cwd=target,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Initialize knowledge directory" in result.stdout


def test_idempotent_preserves_content(tmp_path: Path) -> None:
    """Running init twice does not overwrite user content."""
    target = tmp_path / "knowledge"
    init_knowledge_dir(target)

    # Add custom content to existing files
    custom_index = "# My Custom Index\n"
    (target / "wiki" / "_index.md").write_text(custom_index, encoding="utf-8")

    custom_schema = "# Custom types\n"
    (target / "wiki" / "_schema" / "types.md").write_text(
        custom_schema, encoding="utf-8"
    )

    # Add a user file in raw/
    (target / "raw" / "my-notes.md").write_text("my notes\n", encoding="utf-8")

    # Run init again
    init_knowledge_dir(target)

    # Verify nothing was overwritten
    assert (target / "wiki" / "_index.md").read_text(encoding="utf-8") == custom_index
    assert (target / "wiki" / "_schema" / "types.md").read_text(
        encoding="utf-8"
    ) == custom_schema
    assert (target / "raw" / "my-notes.md").read_text(encoding="utf-8") == "my notes\n"


def test_custom_path(tmp_path: Path) -> None:
    """--path flag directs init to a custom location."""
    custom = tmp_path / "my" / "custom" / "dir"
    result = init_knowledge_dir(custom)

    assert result == custom.resolve()
    assert (custom / "wiki" / "_schema").is_dir()
    assert (custom / "raw" / "sessions").is_dir()


def test_cli_init_default(tmp_path: Path, monkeypatch) -> None:
    """CLI ``athenaeum init --path <dir>`` creates a knowledge dir."""
    from athenaeum.cli import main

    target = tmp_path / "knowledge"
    exit_code = main(["init", "--path", str(target)])

    assert exit_code == 0
    assert (target / "wiki" / "_index.md").is_file()


def _no_git_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hermetically simulate a machine with no git identity."""
    empty = tmp_path / "empty-gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # Never auto-guess an identity from the host's username/hostname.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.useConfigOnly")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    monkeypatch.setenv("EMAIL", "")
    for var in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(var, raising=False)


def test_no_git_identity_sets_repo_local_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """athenaeum#2593: no identity -> repo-local one is set, init succeeds."""
    import subprocess

    _no_git_identity(tmp_path, monkeypatch)
    target = tmp_path / "knowledge"
    init_knowledge_dir(target)

    assert (target / "wiki" / "_index.md").is_file()
    local = subprocess.run(
        ["git", "config", "--local", "user.email"],
        cwd=target,
        capture_output=True,
        text=True,
    )
    assert local.stdout.strip()
    log = subprocess.run(
        ["git", "log", "--oneline"], cwd=target, capture_output=True, text=True
    )
    assert "Initialize knowledge directory" in log.stdout
    # Global config untouched; user told what happened and how to change it.
    assert Path(__import__("os").environ["GIT_CONFIG_GLOBAL"]).read_text() == ""
    err = capsys.readouterr().err
    assert "repo-local" in err and "config user.name" in err


def _failing_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str, stderr: str, code: int = 1
) -> None:
    """Put a ``git`` on PATH whose *verb* fails with *stderr*; every other call is real.

    The storage layer runs ``git -c core.hooksPath=... <verb>``, so the verb is
    not always the first argument.
    """
    import os
    import shutil

    real_git = shutil.which("git")
    assert real_git
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'for a in "$@"; do if [ "$a" = {verb} ]; then\n'
        f'  echo "{stderr}" >&2; exit {code}; fi; done\n'
        f'exec "{real_git}" "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")


def test_failed_init_leaves_no_partial_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#2593: a failure after scaffolding rolls back a fresh dir.

    The commit fails as a missing identity does, and still fails once the
    repo-local identity is set.
    """
    _failing_git(tmp_path, monkeypatch, "commit", "user.name unknown", code=128)
    (tmp_path / "fresh").mkdir()
    target = tmp_path / "fresh" / "knowledge"
    with pytest.raises(SystemExit, match="Nothing was left behind"):
        init_knowledge_dir(target)
    assert not target.exists()
    assert (tmp_path / "fresh").exists()  # only what init created is removed


def test_failed_init_preserves_preexisting_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#2593: rollback never touches a pre-existing dir's content."""
    _failing_git(tmp_path, monkeypatch, "commit", "boom")
    target = tmp_path / "knowledge"
    (target / "raw").mkdir(parents=True)
    (target / "raw" / "keep.md").write_text("mine")
    (target / "notes.txt").write_text("mine")
    with pytest.raises(SystemExit, match="boom"):
        init_knowledge_dir(target)
    assert (target / "raw" / "keep.md").read_text() == "mine"
    assert (target / "notes.txt").read_text() == "mine"
    assert not (target / "wiki").exists()
    assert not (target / ".git").exists()
    assert not (target / "athenaeum.yaml").exists()


def _snapshot(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _assert_clean_git_failure(
    capsys: pytest.CaptureFixture[str], target: Path, command: str, detail: str
) -> None:
    from athenaeum.cli import main

    with pytest.raises(SystemExit) as excinfo:
        main(["init", "--path", str(target)])
    message = str(excinfo.value.code)
    assert command in message and detail in message
    assert len(message.strip().splitlines()) <= 3
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err
    assert "CalledProcessError" not in captured.out + captured.err


def test_non_identity_commit_failure_is_a_clean_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """athenaeum#2730: a non-identity commit failure -> short message, rollback.

    The seed commit now runs with hooks disabled (athenaeum#2901), so a hook can
    no longer be the trigger; the failure is simulated by a ``git`` on PATH.
    """
    _failing_git(tmp_path, monkeypatch, "commit", "hook says no")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "T")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "T")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")

    target = tmp_path / "knowledge"
    target.mkdir()
    (target / "keep.txt").write_text("mine")
    before = _snapshot(target)
    _assert_clean_git_failure(capsys, target, "commit", "hook says no")
    assert _snapshot(target) == before
    assert (target / "keep.txt").read_text() == "mine"


def test_git_add_failure_is_a_clean_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """athenaeum#2730: a failing ``git add`` -> short message, rollback."""
    _failing_git(tmp_path, monkeypatch, "add", "fatal: simulated add failure")

    target = tmp_path / "knowledge"
    _assert_clean_git_failure(capsys, target, "git add .", "simulated add failure")
    assert not target.exists()


def test_init_without_git_binary_exits_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No git on PATH: one-line hint, non-zero exit, nothing created (athenaeum#2778)."""
    from athenaeum.cli import main

    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    target = tmp_path / "knowledge"

    with pytest.raises(SystemExit) as excinfo:
        main(["init", "--path", str(target)])
    assert excinfo.value.code not in (0, None)
    msg = str(excinfo.value.code)
    assert "git" in msg and "install" in msg.lower()
    assert "\n" not in msg.strip()
    assert not target.exists()


def test_force_help_mentions_no_backup(capsys: pytest.CaptureFixture[str]) -> None:
    """`--force` help text should warn that no backup is created (athenaeum#105)."""
    from athenaeum.cli import main

    with pytest.raises(SystemExit):
        main(["init", "--help"])
    captured = capsys.readouterr()
    assert "backup" in captured.out.lower()


def test_templates_dest_without_with_templates_warns(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--templates-dest` without `--with-templates` must emit a stderr
    warning so the user notices the flag was silently ignored (athenaeum#105)."""
    from athenaeum.cli import main

    target = tmp_path / "knowledge"
    custom_dest = tmp_path / "elsewhere"
    exit_code = main(
        [
            "init",
            "--path",
            str(target),
            "--templates-dest",
            str(custom_dest),
        ]
    )

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "warning" in captured.err.lower()
    assert "--templates-dest" in captured.err
    assert "--with-templates" in captured.err
    # Templates were not actually copied.
    assert not custom_dest.exists()


def test_schema_files_match_bundled(tmp_path: Path) -> None:
    """Copied schema files match the bundled originals byte-for-byte."""
    import importlib.resources

    target = tmp_path / "knowledge"
    init_knowledge_dir(target)

    schema_pkg = importlib.resources.files("athenaeum.schema")
    for fname in _SCHEMA_FILES:
        bundled = (schema_pkg / fname).read_text(encoding="utf-8")
        copied = (target / "wiki" / "_schema" / fname).read_text(encoding="utf-8")
        assert copied == bundled, f"schema mismatch: {fname}"


def test_fresh_init_creates_auto_memory_intake_root(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """init creates raw/auto-memory so the first run doesn't warn.

    ``resolve_extra_intake_roots`` warns "extra_intake_root not found" for
    every configured-but-missing root; the default config points at
    ``raw/auto-memory``, so a freshly-inited knowledge dir used to warn on
    the very first ``athenaeum run`` (v0.7.3 release-gate review).
    """
    import logging

    from athenaeum.config import resolve_extra_intake_roots

    target = tmp_path / "knowledge"
    init_knowledge_dir(target)

    auto_memory = target / "raw" / "auto-memory"
    assert auto_memory.is_dir()

    with caplog.at_level(logging.WARNING):
        roots = resolve_extra_intake_roots(target)
    assert auto_memory.resolve() in roots
    assert not [
        r for r in caplog.records if "extra_intake_root not found" in r.getMessage()
    ]


def test_fresh_init_creates_claude_session_intake_root(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """init creates raw/claude-session so the first run doesn't warn (issue
    athenaeum#2313).

    Same rationale as ``test_fresh_init_creates_auto_memory_intake_root``
    above: the default config now also points at ``raw/claude-session`` (the
    ``remember`` MCP tool's write target), so a freshly-inited knowledge dir
    must not warn "extra_intake_root not found" for it, and a long-running
    ``athenaeum serve`` process started right after ``init`` resolves it into
    its extra-roots list from the first call rather than only after the
    directory happens to be created by a later ``remember`` call.
    """
    import logging

    from athenaeum.config import resolve_extra_intake_roots

    target = tmp_path / "knowledge"
    init_knowledge_dir(target)

    claude_session = target / "raw" / "claude-session"
    assert claude_session.is_dir()

    with caplog.at_level(logging.WARNING):
        roots = resolve_extra_intake_roots(target)
    assert claude_session.resolve() in roots
    assert not [
        r for r in caplog.records if "extra_intake_root not found" in r.getMessage()
    ]


def test_init_seed_commit_ignores_a_failing_global_hooks_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#2901: a global ``core.hooksPath`` commit hook cannot abort init."""
    import subprocess

    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for hook in ("pre-commit", "commit-msg", "pre-merge-commit"):
        script = hooks / hook
        script.write_text("#!/bin/sh\necho blocked by hook >&2\nexit 1\n")
        script.chmod(0o755)
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f"[core]\n\thooksPath = {hooks}\n[user]\n\tname = Test\n\temail = test@example.com\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    # Control: the hook really does block an ordinary commit in this environment.
    control = tmp_path / "control"
    subprocess.run(["git", "init", "-q", str(control)], check=True)
    (control / "f.txt").write_text("x")
    subprocess.run(["git", "add", "."], cwd=control, check=True)
    blocked = subprocess.run(
        ["git", "commit", "-q", "-m", "x"], cwd=control, capture_output=True
    )
    assert blocked.returncode != 0

    target = tmp_path / "knowledge"
    init_knowledge_dir(target)

    log = subprocess.run(
        ["git", "log", "--oneline"], cwd=target, capture_output=True, text=True, check=True
    )
    assert "Initialize knowledge directory" in log.stdout


def _hide_chromadb(monkeypatch: pytest.MonkeyPatch, *, installed: bool) -> None:
    import importlib.util

    real = importlib.util.find_spec

    def fake(name: str, *args, **kwargs):
        if name == "chromadb":
            return object() if installed else None
        return real(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake)


def test_init_writes_fts5_when_vector_extra_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#3431: no chromadb, so init must not write a backend that warns on first run."""
    import yaml

    from athenaeum.recall_settings import resolve_search_backend

    _hide_chromadb(monkeypatch, installed=False)
    root = init_knowledge_dir(tmp_path / "kb")
    text = (root / "athenaeum.yaml").read_text(encoding="utf-8")
    assert "\nsearch_backend: fts5\n" in text
    assert "\nsearch_backend: vector\n" not in text
    assert resolve_search_backend(yaml.safe_load(text)) == "fts5"


def test_init_writes_vector_when_vector_extra_is_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml

    from athenaeum.recall_settings import resolve_search_backend

    _hide_chromadb(monkeypatch, installed=True)
    root = init_knowledge_dir(tmp_path / "kb")
    text = (root / "athenaeum.yaml").read_text(encoding="utf-8")
    assert "\nsearch_backend: vector\n" in text
    assert resolve_search_backend(yaml.safe_load(text)) == "vector"


def test_init_never_rewrites_an_existing_search_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "kb"
    root.mkdir()
    (root / "athenaeum.yaml").write_text("search_backend: vector\n", encoding="utf-8")
    _hide_chromadb(monkeypatch, installed=False)
    init_knowledge_dir(root)
    assert (root / "athenaeum.yaml").read_text(encoding="utf-8") == "search_backend: vector\n"


@pytest.mark.parametrize(
    ("umask", "file_mode", "dir_mode"), [(0o022, 0o644, 0o755), (0o077, 0o600, 0o700)]
)
def test_init_written_files_keep_ordinary_permissions(
    tmp_path: Path, umask: int, file_mode: int, dir_mode: int
) -> None:
    """athenaeum#3473: through the storage layer, init's files follow the umask
    (0644 under 022), not the facade's fixed 0600."""
    import gc
    import os

    from athenaeum.init import copy_example_rules, copy_templates

    previous = os.umask(umask)
    try:
        root = init_knowledge_dir(tmp_path / "kb")
        gc.collect()  # the copies must not depend on init's store still being alive
        copy_templates(root / "templates")
        copy_example_rules(root / "rules")
    finally:
        os.umask(previous)
    for relative in (
        "athenaeum.yaml",
        "wiki/_index.md",
        "wiki/_schema/types.md",
        "templates/person.md",
        "rules/contact-bounce.yaml",
    ):
        assert (root / relative).stat().st_mode & 0o777 == file_mode, relative
    for relative in ("raw/sessions", "wiki/_schema", "templates", "rules"):
        assert (root / relative).stat().st_mode & 0o777 == dir_mode, relative


def test_a_failing_rollback_step_does_not_mask_the_original_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rollback is best effort: when one of its steps raises, the failure that
    started it is still the one reported, and the later steps still run."""
    from athenaeum.storage import StorageFacade

    def broken(self, ref):
        raise RuntimeError("rollback step broke")

    monkeypatch.setattr(StorageFacade, "remove_empty_dir", broken)
    _failing_git(tmp_path, monkeypatch, "commit", "boom")
    target = tmp_path / "knowledge"
    with pytest.raises(SystemExit, match="boom"):
        init_knowledge_dir(target)
    # The steps after the broken ones ran: every file and the repository are gone.
    assert [p for p in target.rglob("*") if not p.is_dir()] == []
    assert not (target / ".git").exists()


_INSIDE_ROOT_DESTINATIONS = ["my-templates", "config/rules", ".git/tpl", ".athenaeum/tpl"]


@pytest.mark.parametrize("relative", _INSIDE_ROOT_DESTINATIONS)
@pytest.mark.parametrize("what", ["templates", "rules"])
def test_a_destination_the_knowledge_directory_cannot_hold_is_refused_before_init(
    tmp_path: Path, relative: str, what: str
) -> None:
    """A custom destination inside the root but in none of its own directories is
    refused with one line, and the check itself creates nothing."""
    from athenaeum.init import check_copy_destination

    root = tmp_path / "knowledge"
    root.mkdir()
    # The check takes the folder init is about to make a store of (athenaeum#3919).
    with pytest.raises(SystemExit) as excinfo:
        check_copy_destination(root / relative, root, what=what)
    message = str(excinfo.value.code)
    assert message.startswith(f"athenaeum init: {what} destination must be outside")
    assert "\n" not in message
    # At most the (empty) ``excluded`` directory of the store the check opens.
    assert {p.name for p in root.iterdir()} <= {"excluded"}


@pytest.mark.parametrize("relative", ["templates", "rules", "templates/mine"])
def test_a_destination_in_the_roots_own_directories_or_outside_it_is_accepted(
    tmp_path: Path, relative: str
) -> None:
    from athenaeum.init import check_copy_destination

    root = tmp_path / "knowledge"
    root.mkdir()
    check_copy_destination(root / relative, root)
    check_copy_destination(tmp_path / "elsewhere", root, what="rules")
    # At most the (empty) ``excluded`` directory of the store the check opens.
    assert {p.name for p in root.iterdir()} <= {"excluded"}
    assert not (tmp_path / "elsewhere").exists()


@pytest.mark.parametrize("relative", _INSIDE_ROOT_DESTINATIONS)
def test_copying_into_a_refused_destination_exits_cleanly_and_writes_nothing(
    tmp_path: Path, relative: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the up-front check the copy itself refuses: one line, no traceback,
    nothing created (develop wrote the files; a raw ValueError escaped before)."""
    from athenaeum.init import copy_example_rules, copy_templates

    # The snapshot lists .git, and init's seed commit could start git's background
    # maintenance, whose objects/maintenance.lock would race it (athenaeum#3934).
    # The repository does not exist until init creates it, so turn maintenance off
    # through the environment, before that commit.
    for i, (key, value) in enumerate((("maintenance.auto", "false"), ("gc.auto", "0"))):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", value)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    root = init_knowledge_dir(tmp_path / "knowledge")
    before = _snapshot(root)
    for copy, what in ((copy_templates, "templates"), (copy_example_rules, "rules")):
        with pytest.raises(SystemExit) as excinfo:
            copy(root / relative)
        assert str(excinfo.value.code).startswith(f"athenaeum init: {what} destination")
    assert _snapshot(root) == before


def test_copying_outside_the_knowledge_directory_still_works(tmp_path: Path) -> None:
    from athenaeum.init import (
        _RULE_EXAMPLE_FILES,
        _TEMPLATE_FILES,
        copy_example_rules,
        copy_templates,
    )

    init_knowledge_dir(tmp_path / "knowledge")
    written, skipped = copy_templates(tmp_path / "elsewhere" / "tpl")
    assert (written, skipped) == (_TEMPLATE_FILES, [])
    assert (tmp_path / "elsewhere" / "tpl" / "person.md").is_file()
    written, skipped = copy_example_rules(tmp_path / "elsewhere" / "rules")
    assert (written, skipped) == (_RULE_EXAMPLE_FILES, [])
