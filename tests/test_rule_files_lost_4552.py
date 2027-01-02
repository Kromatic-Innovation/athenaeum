# SPDX-License-Identifier: Apache-2.0
"""A privacy rule whose file is gone does not go away without a word (athenaeum#4552).

Every name here is invented."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import storage
from athenaeum.cli import main
from athenaeum.config_core import ConfigFileError, UnusableConfig
from athenaeum.privacy_rules import page_rules
from athenaeum.raw_access import raw_files_shown
from athenaeum.request_context import REMOTE_CALL
from athenaeum.storage import IndexedSurface, facade_for, load_config, local, write_raw_intake
from athenaeum.storage.config_file import settings_notes
from athenaeum.storage.local import SETTINGS_RECORD_RELPATH, merge_settings_records, settings_record
from tests.environ_support import child_environ
from tests.privacy_support import VAULT_ADAPTER, Model, compile_store, note, opened, seed

FERN = {"name": "fern", "select": {"page_type": "person"}, "to": {"store": "vault"}}
MOSS = {"name": "moss", "select": {"page_type": "recipe"}, "to": {"store": "vault"}}
CONTACT = {
    "name": "contact-details",
    "description": "An address of a person.",
    "detectors": ["email"],
    "to": {"field": "pii", "in": "vault"},
}


def _git(root: Path, *args: str) -> str:
    argv = ["git", "-C", str(root), *args]
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout


def _rule(root: Path, rule: dict[str, Any], name: str = "") -> Path:
    path = root / "privacy-rules" / (name or f"{rule['name']}.yaml")
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(rule), encoding="utf-8")
    return path


def _settings(root: Path, **privacy: Any) -> None:
    config = {"storage": {"history": _history(root), "adapters": VAULT_ADAPTER}}
    if privacy:
        config["privacy"] = privacy
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


def _history(root: Path) -> str:
    return "git" if (root / ".git").exists() else "none"


@pytest.fixture(params=["git", "none"])
def root(request: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A store with one rule in a file. It is known from a commit, or from the record that a
    first note makes."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    path = seed(tmp_path / "k", {}, pages={})
    if request.param == "git":
        _git(path, "init", "-q")
    _settings(path)
    _rule(path, FERN)
    if request.param == "git":
        _git(path, "add", "-A")
        _git(path, "commit", "-qm", "settings")
    else:
        with opened(path):
            write_raw_intake(path / "raw" / "sessions", "A first note.\n")
    assert _why(path) is None
    return path


def _why(root: Path) -> str | None:
    config = load_config(root)
    return config.reason if isinstance(config, UnusableConfig) else None


@pytest.mark.parametrize("how", ["file", "folder"])
def test_a_rule_whose_file_is_gone_stops(root: Path, how: str) -> None:
    before = (root / "privacy-rules" / "fern.yaml").read_text(encoding="utf-8")
    (root / "privacy-rules" / "fern.yaml").unlink()
    if how == "folder":
        (root / "privacy-rules").rmdir()

    why = _why(root)

    assert why is not None and "`fern`" in why and "removed_rules: [fern]" in why
    with pytest.raises(ConfigFileError):
        storage.require_usable_config_file(root)
    if _history(root) == "git":
        assert "checkout HEAD -- privacy-rules/fern.yaml" in why
        _git(root, "checkout", "HEAD", "--", "privacy-rules/fern.yaml")
    else:
        _rule(root, FERN)
    assert (root / "privacy-rules" / "fern.yaml").read_text(encoding="utf-8") == before
    assert _why(root) is None  # in the same process
    storage.require_usable_config_file(root)


def test_the_owner_can_say_that_a_rule_was_removed(root: Path) -> None:
    (root / "privacy-rules" / "fern.yaml").unlink()
    _settings(root, removed_rules=["fern"])
    assert _why(root) is None
    storage.require_usable_config_file(root)


def test_a_removed_rule_that_is_back_applies_and_is_named(root: Path) -> None:
    _settings(root, removed_rules=["fern", "gone"])
    assert _why(root) is None
    assert [rule.name for rule in page_rules(load_config(root)).rules] == ["fern"]
    (said,) = settings_notes(root)
    assert "`fern`" in said and "applies" in said


def test_a_rule_goes_by_its_name_and_not_by_its_file(root: Path) -> None:
    path = root / "privacy-rules" / "fern.yaml"
    path.rename(path.with_name("people.yaml"))
    assert _why(root) is None
    path.with_name("people.yaml").unlink()
    _settings(root, rules=[FERN])
    assert _why(root) is None


def test_a_rule_added_later_is_known_with_the_next_note_or_commit(root: Path) -> None:
    second = _rule(root, MOSS)
    if _history(root) == "git":
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "a second rule")
    else:
        with opened(root):
            write_raw_intake(root / "raw" / "sessions", "A second note.\n")
    second.unlink()
    assert "`moss`" in (_why(root) or "")


def test_a_file_that_holds_another_rule_now(root: Path) -> None:
    path = root / "privacy-rules" / "fern.yaml"
    path.write_text(yaml.safe_dump(MOSS), encoding="utf-8")
    why = _why(root) or ""
    assert "`fern`" in why
    if _history(root) == "git":  # it was never recorded: only the commit has it
        assert not (root / SETTINGS_RECORD_RELPATH).exists()
        assert "show HEAD:privacy-rules/fern.yaml` prints it" in why and "checkout" not in why
    path.write_text("# mine\n" + yaml.safe_dump(FERN), encoding="utf-8")
    assert _why(root) is None


def test_a_record_is_never_seen_half_written(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local.write_settings_record(root, frozenset({"rule:fern", "storage"}))
    before = (root / SETTINGS_RECORD_RELPATH).read_bytes()

    def stop(*_: Any, **__: Any) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(os, "replace", stop)
    with pytest.raises(OSError, match="no space left"):
        local.write_settings_record(root, frozenset({"rule:moss"}))
    assert (root / SETTINGS_RECORD_RELPATH).read_bytes() == before


def test_a_rule_of_the_shipped_name_is_missed_too(root: Path) -> None:
    path = _rule(root, CONTACT)
    if _history(root) == "git":
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "my own")
    else:
        with opened(root):
            write_raw_intake(root / "raw" / "sessions", "A second note.\n")
    path.unlink()
    assert "`contact-details`" in (_why(root) or "")


def _committed(tmp_path: Path) -> Path:
    path = seed(tmp_path / "g", {}, pages={})
    _git(path, "init", "-q")
    _settings(path)
    _rule(path, FERN)
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "settings")
    (path / "privacy-rules" / "fern.yaml").unlink()
    _git(path, "commit", "-qam", "gone")
    return path


def test_a_rule_retired_and_committed_before_there_was_a_record_is_not_lost(tmp_path: Path) -> None:
    assert _why(_committed(tmp_path)) is None


def test_with_a_record_a_committed_deletion_stops_and_names_the_last_version(
    tmp_path: Path,
) -> None:
    path = _committed(tmp_path)
    record = path / SETTINGS_RECORD_RELPATH
    record.parent.mkdir()
    record.write_text("sections: rule:fern storage\n", encoding="utf-8")
    why = _why(path) or ""
    gone = _git(path, "rev-parse", "HEAD")[:12]
    assert f"checkout '{gone}^' -- privacy-rules/fern.yaml" in why


def test_a_record_joined_after_a_sync_keeps_the_rules_of_both() -> None:
    joined = merge_settings_records(b"sections: rule:fern\n", b"sections: rule:moss storage\n")
    assert joined is not None and joined.endswith(b"sections: rule:fern rule:moss storage\n")


def test_a_record_of_a_rule_alone_says_nothing_about_the_settings_file(tmp_path: Path) -> None:
    path = seed(tmp_path / "k", {}, pages={})
    _rule(path, FERN)
    record = path / SETTINGS_RECORD_RELPATH
    record.parent.mkdir()
    record.write_text("sections: rule:fern\n", encoding="utf-8")
    assert settings_record(path) == {"rule:fern"}
    (path / "athenaeum.yaml").unlink()
    assert _why(path) is None


@pytest.mark.parametrize(
    ("before", "now", "stops"),
    [
        ({"rules": [MOSS]}, {"rules": None}, True),
        ({"rules": [MOSS]}, {"rules": []}, False),
        ({"removed_rules": ["old"]}, {"removed_rules": ["old"], "rules": None}, False),
    ],
    ids=["cut", "written-out", "never-had-rules"],
)
def test_rules_with_nothing_after_it(
    root: Path, before: dict[str, Any], now: dict[str, Any], stops: bool
) -> None:
    _settings(root, **before)
    if _history(root) == "git":
        _git(root, "commit", "-qam", "rules")
    else:
        with opened(root):
            write_raw_intake(root / "raw" / "sessions", "A second note.\n")
    _settings(root, **now)
    why = _why(root)
    assert (why is not None) is stops
    if stops:
        assert "`rules:` under `privacy:`" in str(why) and "rules: []" in str(why)


PRIVATE = "---\ntype: person\nname: Fern Ash\nuid: aaaa0077\n---\n\nzzprivate words.\n"


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_no_run_makes_a_public_page_after_the_loss(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note(root, 5, PRIVATE)
    (root / "privacy-rules" / "fern.yaml").unlink()
    with pytest.raises((ConfigFileError, SystemExit)):
        if compile_store(root, Model({}), monkeypatch, batch=batch) != 0:
            raise SystemExit(1)
    held = [
        path.relative_to(root).as_posix()
        for path in root.rglob("*.md")
        if "zzprivate" in path.read_text(encoding="utf-8")
    ]
    assert len(held) == 1 and held[0].startswith("raw/")
    if _history(root) == "git":
        assert "zzprivate" not in _git(root, "log", "--all", "-p")


@pytest.mark.parametrize("command", [["run"], ["reindex"], ["doctor"], ["status", "--scan"]])
def test_the_commands_stop_and_name_the_rule(
    root: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    (root / "privacy-rules" / "fern.yaml").unlink()
    where = "--knowledge-root" if command == ["run"] else "--path"
    assert main([*command, where, str(root)]) != 0
    said = capsys.readouterr()
    assert "`fern`" in said.out + said.err and "removed_rules" in said.out + said.err


def _waiting(root: Path) -> str:
    """The name of a private note that no run has taken in."""
    with opened(root):
        return write_raw_intake(root / "raw" / "sessions", PRIVATE).name


def _lose(root: Path, how: str) -> None:
    if how == "rule":
        (root / "privacy-rules" / "fern.yaml").unlink()
    else:
        (root / "athenaeum.yaml").write_text("", encoding="utf-8")


@pytest.mark.parametrize("how", ["rule", "settings"])
def test_an_http_server_shows_no_waiting_note_and_does_not_start(
    root: Path, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    name = _waiting(root)
    config = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    config["recall"] = {"extra_intake_roots": ["raw/sessions"]}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    _lose(root, how)
    lost = load_config(root)
    folders = [IndexedSurface("sessions", root / "raw" / "sessions", intake=True)]
    token = REMOTE_CALL.set(True)
    try:
        shown = raw_files_shown(facade_for(root, lost), lost, folders)
    finally:
        REMOTE_CALL.reset(token)
    assert shown is not None and not shown(f"sessions/{name}")
    assert main(["serve", "--transport", "http", "--path", str(root)]) == 1
    assert "The server was not started." in capsys.readouterr().err


@pytest.mark.parametrize("how", ["rule", "settings"])
def test_the_viewer_shows_nothing_of_a_waiting_note(
    root: Path, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    _waiting(root)
    _lose(root, how)
    main(["viewer", "--json", "--path", str(root)])
    said = capsys.readouterr()
    assert "zzprivate" not in said.out + said.err and "Fern Ash" not in said.out + said.err


@pytest.mark.parametrize("how", ["rule", "settings"])
@pytest.mark.parametrize("event", ["SessionEnd", "UserPromptSubmit"])
def test_a_session_hook_writes_no_page_and_shows_no_note(
    root: Path, tmp_path: Path, how: str, event: str
) -> None:
    _waiting(root)
    _lose(root, how)
    said = {"hook_event_name": event, "session_id": "s1", "cwd": str(root),
            "prompt": "What does Fern Ash say, the zzprivate words?"}  # fmt: skip
    module = "claude_code_lifecycle" if event == "SessionEnd" else "claude_code_adapter"
    env = child_environ({**os.environ, "KNOWLEDGE_ROOT": str(root),
           "ATHENAEUM_KNOWLEDGE_ROOT": str(root),
           "ATHENAEUM_CACHE_DIR": str(tmp_path / "cache"), "HOME": str(tmp_path)})  # fmt: skip
    argv = [sys.executable, "-m", f"athenaeum.{module}"]
    done = subprocess.run(
        [*argv, *(["rebuild", "--force"] if event == "SessionEnd" else [])],
        input=json.dumps(said), capture_output=True, text=True, env=child_environ(env), timeout=90,
    )  # fmt: skip
    assert "zzprivate" not in done.stdout + done.stderr
    assert not list((root / "wiki").glob("*.md"))


def test_no_note_is_remembered_after_the_loss(root: Path) -> None:
    _lose(root, "rule")
    before = sorted(root.rglob("*.md"))
    with pytest.raises(ConfigFileError, match="`fern`"):
        _waiting(root)
    assert sorted(root.rglob("*.md")) == before
