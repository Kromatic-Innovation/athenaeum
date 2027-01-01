# SPDX-License-Identifier: Apache-2.0
"""A store that had settings does not go on with the defaults without them (athenaeum#4552)."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import storage, sync_integrate
from athenaeum._cli_shared import _refuse_unusable_config
from athenaeum.cli import main
from athenaeum.config_core import ConfigFileError, UnusableConfig
from athenaeum.search import FTS5Backend, VectorBackend
from athenaeum.storage.backends.gitexec import GitTimeoutError
from tests import test_relevance_index_policy_4492 as policy

collection = policy.collection

_RECORD = "wiki/_store/settings-seen"
_HARMLESS = "auto_recall: true\n"


def _private(root: str) -> dict[str, Any]:
    off = {"embedded": False, "recallable": False, "merge_eligible": False}
    found = {"backing_store": "markdown", "surface_root": root, "sensitive": True}
    return {**found, "corpus_policy": off}


_SETTINGS = {"storage": {"adapters": {"mine": _private("mine")}, "mapping": {"pii": "mine"}}}


def _git(root: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.run(
        ["git", "-C", str(root), *who, *args], check=True, capture_output=True, text=True
    ).stdout


def _store(tmp_path: Path, settings: str | None, *, committed: bool = False) -> Path:
    root = tmp_path / "k"
    (root / "wiki").mkdir(parents=True)
    if settings is not None:
        (root / "athenaeum.yaml").write_text(settings, encoding="utf-8")
    if committed:
        _git(root, "init", "-q")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "settings", "--allow-empty")
    return root


def _write(root: Path) -> None:
    store = storage.facade_for(root, storage.load_config(root))
    store.put(storage.Ref("pages", "a.md"), b"---\nname: a\nuid: a1\n---\n\na\n")


def _lose(root: Path, how: str) -> None:
    path = root / "athenaeum.yaml"
    path.unlink() if how == "deleted" else path.write_text("" if how == "empty" else "# x\n")


def _unusable(root: Path) -> str | None:
    config = storage.load_config(root)
    return config.reason if isinstance(config, UnusableConfig) else None


@pytest.mark.parametrize("how", ["empty", "comments", "deleted"])
def test_a_committed_file_that_is_lost_stops(tmp_path: Path, how: str) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    head = _git(root, "rev-parse", "HEAD")[:12]
    _lose(root, how)

    reason = _unusable(root)

    assert reason is not None and "had settings" in reason
    assert f"git -C {shlex.quote(str(root))} checkout {head} -- athenaeum.yaml" in reason
    with pytest.raises(ConfigFileError):
        storage.require_usable_config_file(root)
    assert _refuse_unusable_config(storage.load_config(root)) == 1


def test_the_last_version_with_content_counts_not_only_the_head(tmp_path: Path) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    good = _git(root, "rev-parse", "HEAD")[:12]
    _lose(root, "empty")
    _git(root, "commit", "-q", "-am", "emptied by a sync")

    assert f"checkout {good}" in (_unusable(root) or "")


@pytest.mark.parametrize("how", ["empty", "deleted"])
def test_a_store_without_history_is_known_by_its_record(tmp_path: Path, how: str) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS))
    storage.facade_for(root, storage.load_config(root))
    assert not (root / _RECORD).exists()  # opening and reading record nothing
    _write(root)
    record = (root / _RECORD).read_text(encoding="utf-8")
    assert "mine" not in record and str(root) not in record

    _lose(root, how)

    assert "had settings" in (_unusable(root) or "")


@pytest.mark.parametrize("settings", [None, "", _HARMLESS, "storage:\n  history: none\n"])
def test_a_new_store_is_never_stopped(tmp_path: Path, settings: str | None) -> None:
    root = _store(tmp_path, settings)  # nothing committed: only the record could mark it
    _write(root)
    assert not (root / _RECORD).exists()
    _lose(root, "empty")

    assert _unusable(root) is None
    _write(root)


_COMMANDS = [["run", "--dry-run"], ["run"], ["run", "--batch-mode"], ["reindex"]]


@pytest.mark.parametrize("command", _COMMANDS)
def test_the_commands_stop_and_the_harmless_key_lets_them_go_on(
    tmp_path: Path, command: list[str], capsys: pytest.CaptureFixture[str], monkeypatch: Any
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    # `run` wants a key; nothing here calls a model, and no call could leave the machine
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    head = _git(root, "rev-parse", "HEAD")
    for how in ("empty", "deleted"):
        _lose(root, how)
        assert main([*command, "--path", str(root)]) != 0
        assert "had settings" in "".join(capsys.readouterr())
        assert _git(root, "rev-parse", "HEAD") == head  # the loss is not committed

    (root / "athenaeum.yaml").write_text(_HARMLESS, encoding="utf-8")
    (root / "wiki" / "later.md").write_text("---\nname: later\nuid: later1\n---\n\nlater\n")

    assert _unusable(root) is None
    assert main([*command, "--path", str(root)]) == 0
    assert "had settings" not in "".join(capsys.readouterr())
    if command[0] == "run" and "--dry-run" not in command:
        assert _git(root, "rev-parse", "HEAD") != head  # it wrote and committed
    if command == ["reindex"]:
        assert "later.md" in set(FTS5Backend().list_surface(tmp_path / "cache", "wiki"))


def test_an_http_server_is_not_started(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    _lose(root, "empty")

    assert main(["serve", "--transport", "http", "--path", str(root)]) == 1

    said = capsys.readouterr().err
    assert "The server was not started." in said and "no `access:` block" in said


@pytest.mark.parametrize("section", ["storage", "privacy", "access", "recall"])
def test_a_section_that_is_no_set_of_fields_is_refused(tmp_path: Path, section: str) -> None:
    root = _store(tmp_path, f"{section}: 7\n")
    assert f"`{section}:` must be a set of fields" in (_unusable(root) or "")


def test_an_empty_file_and_a_misspelt_storage_key_are_reported(tmp_path: Path) -> None:
    root = _store(tmp_path, "")
    assert any("is empty" in n for n in storage.settings_notes(root))
    (root / "athenaeum.yaml").write_text("# as init writes it\n", encoding="utf-8")
    assert storage.settings_notes(root) == []
    (root / "athenaeum.yaml").write_text("storage:\n  mappign: {}\n", encoding="utf-8")
    assert any("storage.mapping" in n for n in storage.settings_notes(root))


def _indexed(root: Path, cache: Path) -> set[str]:
    FTS5Backend().build_index(storage.facade_for(root), cache, config=storage.load_config(root))
    return set(FTS5Backend().list_surface(cache, "wiki"))


def _pages(root: Path) -> None:
    for name, kind in (("plain", "reference"), ("secret", "concept")):
        (root / "wiki" / f"{name}.md").write_text(
            f"---\nname: {name}\nuid: {name}1\ntype: {kind}\n---\n\n{name} text\n"
        )


@pytest.mark.parametrize("how", ["rule", "route"])
def test_a_page_that_becomes_private_leaves_the_index_at_an_ordinary_build(
    tmp_path: Path, how: str
) -> None:
    root = _store(tmp_path, _HARMLESS)
    _pages(root)
    assert "secret.md" in _indexed(root, tmp_path / "cache")

    settings: dict[str, Any] = {"storage": {"adapters": {"mine": _private("mine")}}}
    if how == "rule":
        settings["privacy"] = {
            "rules": [{"name": "r", "select": {"page_type": "concept"}, "to": {"store": "mine"}}]
        }
    else:
        settings["storage"]["mapping"] = {"concept": "mine"}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")

    assert _indexed(root, tmp_path / "cache") == {"plain.md"}


def test_a_build_on_settings_that_cannot_be_used_keeps_the_old_index(tmp_path: Path) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    _pages(root)
    cache = tmp_path / "cache"
    before = _indexed(root, cache)
    (root / "wiki" / "new.md").write_text("---\nname: new\nuid: new1\n---\n\nnew\n")
    _lose(root, "empty")

    assert _indexed(root, cache) == before
    with pytest.raises(ConfigFileError):
        _indexed(root, tmp_path / "other-cache")


def test_a_dry_run_writes_no_record(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS))

    main(["run", "--dry-run", "--path", str(root)])
    main(["doctor", "--path", str(root)])

    assert not (root / _RECORD).exists()


def test_a_committed_deletion_still_names_the_last_version(tmp_path: Path) -> None:
    root = _store(tmp_path / "with space", yaml.safe_dump(_SETTINGS), committed=True)
    good = _git(root, "rev-parse", "HEAD")[:12]
    _lose(root, "deleted")
    _git(root, "commit", "-q", "-am", "deleted by a sync")

    assert f"git -C '{root}' checkout {good}" in (_unusable(root) or "")


_DOCUMENTED = ("adapters", "backend", "git", "history", "intake_roots", "mapping", "routes")


@pytest.mark.parametrize("key", [*_DOCUMENTED, "pii_scan_exclude"])
def test_a_known_storage_key_is_not_reported_and_a_misspelling_is(tmp_path: Path, key: str) -> None:
    root = _store(tmp_path, f"storage:\n  {key}: {{}}\n")
    assert storage.settings_notes(root) == []
    (root / "athenaeum.yaml").write_text(f"storage:\n  {key[:-1]}: {{}}\n", encoding="utf-8")
    assert any(f"storage.{key}" in note for note in storage.settings_notes(root))


def _vectors(root: Path, cache: Path) -> None:
    VectorBackend().build_index(storage.facade_for(root), cache, config=storage.load_config(root))


@pytest.mark.parametrize("how", ["rule", "route"])
def test_the_vector_index_drops_a_page_that_becomes_private(
    tmp_path: Path, how: str, collection: policy.Collection
) -> None:
    root = _store(tmp_path, _HARMLESS)
    _pages(root)
    _vectors(root, tmp_path / "cache")
    assert any(i.endswith("secret.md") for i in collection.ids)

    settings: dict[str, Any] = {"storage": {"adapters": {"mine": _private("mine")}}}
    if how == "rule":
        settings["privacy"] = {
            "rules": [{"name": "r", "select": {"page_type": "concept"}, "to": {"store": "mine"}}]
        }
    else:
        settings["storage"]["mapping"] = {"concept": "mine"}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")
    _vectors(root, tmp_path / "cache")

    assert {i.rsplit("/", 1)[-1] for i in collection.ids} == {"plain.md"}


def test_the_vector_index_is_kept_on_settings_that_cannot_be_used(
    tmp_path: Path, collection: policy.Collection
) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    _pages(root)
    _vectors(root, tmp_path / "cache")
    before = set(collection.ids)
    (root / "wiki" / "new.md").write_text("---\nname: new\nuid: new1\n---\n\nnew\n")
    _lose(root, "empty")

    _vectors(root, tmp_path / "cache")

    assert collection.ids == before


def _key(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")


_CUT = [
    "storage:\n",
    "privacy:\n",
    "access:\n",
    "storage:\nadapters:\n  mine: {}\n",
    "auto_recall: false\nstorage:\n",
]


@pytest.mark.parametrize("cut", _CUT)
def test_a_file_cut_after_a_section_name_stops_a_run(
    tmp_path: Path, cut: str, monkeypatch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    _key(monkeypatch, tmp_path)
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    head = _git(root, "rev-parse", "HEAD")
    (root / "athenaeum.yaml").write_text(cut, encoding="utf-8")
    note = root / "raw" / "notes" / "n.md"
    note.parent.mkdir(parents=True)
    note.write_text("Ada Example, ada@example.com\n", encoding="utf-8")

    assert main(["run", "--path", str(root)]) != 0
    assert note.exists() and list((root / "wiki").rglob("*.md")) == []

    assert "had settings" in "".join(capsys.readouterr())
    assert (root / "athenaeum.yaml").read_text(encoding="utf-8") == cut
    assert _git(root, "rev-parse", "HEAD") == head


def test_an_empty_section_is_only_reported_in_a_store_without_settings(tmp_path: Path) -> None:
    root = _store(tmp_path, "storage:\n", committed=True)

    assert _unusable(root) is None
    assert any("`storage:` is there and empty" in n for n in storage.settings_notes(root))


def test_a_store_athenaeum_made_and_ran_in_has_no_settings_to_lose(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _key(monkeypatch, tmp_path)
    root = tmp_path / "k"
    assert main(["init", "--path", str(root)]) == 0
    assert main(["run", "--path", str(root)]) == 0
    assert not (root / _RECORD).exists()

    (root / "athenaeum.yaml").unlink()

    assert _unusable(root) is None
    assert main(["run", "--path", str(root)]) == 0


@pytest.mark.parametrize(
    "settings",
    [
        "auto_recall: false\n",
        "storage:\n  intake_roots:\n  - {link: raw/x, target: /nowhere/x}\n\n  history: git\n",
        "privacy:\n  rules: []\n",
    ],
)
def test_what_marks_no_store(tmp_path: Path, settings: str) -> None:
    root = _store(tmp_path, settings, committed=True)
    _write(root)
    assert not (root / _RECORD).exists()
    _lose(root, "deleted")
    assert _unusable(root) is None


@pytest.mark.parametrize("committed", [True, False])
def test_an_access_section_marks_a_store(tmp_path: Path, committed: bool) -> None:
    root = _store(tmp_path, "access:\n  default: deny\n", committed=committed)
    storage.config_file.note_settings(root)
    _lose(root, "deleted")
    assert "had settings" in (_unusable(root) or "")


def test_a_record_that_cannot_be_written_is_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS))
    folder = root / "wiki" / "_store"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        _write(root)
    finally:
        folder.chmod(0o700)
    assert "could not record" in caplog.text


def test_a_file_where_the_record_folder_goes_is_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS))
    (root / "wiki" / "_store").write_text("in the way", encoding="utf-8")

    storage.config_file.note_settings(root)

    assert "could not record" in caplog.text


@pytest.mark.parametrize("command", [["status"], ["decisions", "list"]])
def test_a_read_only_command_writes_no_record(
    tmp_path: Path, command: list[str], monkeypatch: Any
) -> None:
    _key(monkeypatch, tmp_path)
    root = tmp_path / "k"
    assert main(["init", "--path", str(root)]) == 0
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(_SETTINGS), encoding="utf-8")

    assert main([*command, "--path", str(root)]) == 0
    assert not (root / _RECORD).exists()
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "settings")
    _lose(root, "empty")

    assert main([*command, "--path", str(root)]) == 0  # a read goes on


def test_init_in_a_stopped_store_makes_nothing(tmp_path: Path) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS))
    _write(root)
    _lose(root, "empty")

    assert main(["init", "--path", str(root)]) != 0

    assert not (root / ".git").exists()


@pytest.mark.parametrize("failure", ["timeout", "no git", "damaged"])
def test_history_that_cannot_be_read_is_said(
    tmp_path: Path, failure: str, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    _write(root)
    _lose(root, "empty")

    def broken(*_a: Any, **_k: Any) -> Any:
        if failure == "timeout":
            raise GitTimeoutError(1.0, ["git", "log"], None, None, argv=["git", "log"])
        if failure == "no git":
            raise FileNotFoundError("git")
        return subprocess.CompletedProcess([], 128, "", "fatal: bad object HEAD")

    monkeypatch.setattr(storage.config_file, "run_git", broken)

    assert "had settings" in (_unusable(root) or "")  # the record still knows
    assert "history of athenaeum.yaml could not be read" in caplog.text


def test_the_history_is_read_once_until_it_moves(tmp_path: Path, monkeypatch: Any) -> None:
    root = _store(tmp_path, "auto_recall: false\n", committed=True)
    _lose(root, "deleted")
    calls: list[str] = []
    real = storage.config_file.run_git

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(args[1])
        return real(*args, **kwargs)

    monkeypatch.setattr(storage.config_file, "run_git", counted)

    for _ in range(5):
        assert _unusable(root) is None

    assert calls.count("log") == 1


def test_a_run_goes_on_when_the_record_cannot_be_written(
    tmp_path: Path, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _key(monkeypatch, tmp_path)
    root = tmp_path / "k"
    assert main(["init", "--path", str(root)]) == 0
    mine = {"storage": {"adapters": {"mine": _private("mine")}}}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(mine), encoding="utf-8")
    note = "---\nuid: aaaa0001\ntype: concept\nname: Fern\n---\n\nThey print by hand.\n"
    raw = root / "raw" / "notes"
    raw.mkdir(parents=True, exist_ok=True)
    (raw / "20260101T000000Z-aaaa0001.md").write_text(note, encoding="utf-8")
    folder = root / "wiki" / "_store"
    folder.mkdir(exist_ok=True)
    folder.chmod(0o500)
    try:
        assert main(["run", "--path", str(root)]) == 0
    finally:
        folder.chmod(0o700)
    assert "could not record" in caplog.text


def test_a_read_through_the_store_writes_no_record(tmp_path: Path) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS))
    _pages(root)
    store = storage.facade_for(root, storage.load_config(root))

    store.undecided_values("plain.md", (root / "wiki" / "plain.md").read_bytes())

    assert not (root / _RECORD).exists()


_RULE = {"name": "r", "select": {"page_type": "concept"}, "to": {"store": "mine"}}
_SECTION = {"privacy": {"rules": [_RULE]}, "access": {"default": "deny"}}


# without the mapping of _SETTINGS, which `run` refuses without its storage.routes
_STORE_ONLY = {"storage": {"adapters": {"mine": _private("mine")}}}


def _with(section: str) -> str:
    return yaml.safe_dump({**_STORE_ONLY, section: _SECTION[section]})


def _commented_out(section: str) -> str:
    return yaml.safe_dump(_STORE_ONLY) + f"{section}:\n  # nothing here for now\n"


def _untracked(root: Path) -> None:
    """A repository, as `run` wants one, whose history never held athenaeum.yaml."""
    _git(root, "init", "-q")
    _git(root, "commit", "-q", "-m", "empty", "--allow-empty")


def _three_commands(root: Path, monkeypatch: Any, capsys: Any) -> list[tuple[int, str]]:
    """``run``, ``reindex`` and an HTTP server that is never really started."""
    monkeypatch.setattr("fastmcp.FastMCP.run", lambda *_a, **_k: None)
    found = []
    for command in (["run"], ["reindex"], ["serve", "--transport", "http"]):
        code = main([*command, "--path", str(root)])
        found.append((code, "".join(capsys.readouterr())))
    return found


@pytest.mark.parametrize("state", ["new", "committed", "record"])
@pytest.mark.parametrize("section", ["privacy", "access"])
def test_an_empty_section_that_never_had_content_stops_nothing(
    tmp_path: Path, section: str, state: str, monkeypatch: Any, capsys: Any
) -> None:
    _key(monkeypatch, tmp_path)
    root = _store(tmp_path, _commented_out(section), committed=state == "committed")
    if state != "committed":
        _untracked(root)
    if state == "record":
        _write(root)
        assert (root / _RECORD).exists()

    for code, said in _three_commands(root, monkeypatch, capsys):
        assert code == 0, said
        assert "had settings" not in said


@pytest.mark.parametrize("state", ["committed", "record"])
@pytest.mark.parametrize("section", ["privacy", "access"])
def test_rules_commented_out_on_purpose_are_asked_about_once(
    tmp_path: Path, section: str, state: str, monkeypatch: Any, capsys: Any
) -> None:
    _key(monkeypatch, tmp_path)
    root = _store(tmp_path, _with(section), committed=state == "committed")
    if state == "record":
        _untracked(root)
        _write(root)
        record = (root / _RECORD).read_text(encoding="utf-8")
        rules = ["privacy.rules"] if section == "privacy" else []
        assert f"sections: {' '.join(sorted(['storage', section, *rules]))}\n" in record
        assert "mine" not in record and "concept" not in record
    (root / "athenaeum.yaml").write_text(_commented_out(section), encoding="utf-8")

    for code, said in _three_commands(root, monkeypatch, capsys):
        assert code != 0, said
        assert f"delete the line `{section}:` if you left it empty on purpose" in said

    (root / "athenaeum.yaml").write_text(yaml.safe_dump(_STORE_ONLY), encoding="utf-8")
    for code, said in _three_commands(root, monkeypatch, capsys):
        assert code == 0, said


def test_an_only_section_is_not_told_to_be_deleted(tmp_path: Path) -> None:
    root = _store(tmp_path, yaml.safe_dump({"privacy": _SECTION["privacy"]}), committed=True)
    (root / "athenaeum.yaml").write_text("privacy:\n", encoding="utf-8")

    reason = _unusable(root) or ""

    assert _HARMLESS.strip() in reason and "delete the line" not in reason


def test_a_history_read_that_failed_once_is_asked_again(tmp_path: Path, monkeypatch: Any) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    _lose(root, "empty")
    real = storage.config_file.run_git
    failures = [True]

    def slow_once(*args: Any, **kwargs: Any) -> Any:
        if failures:
            failures.pop()
            raise GitTimeoutError(1.0, ["git", "log"], None, None, argv=["git", "log"])
        return real(*args, **kwargs)

    monkeypatch.setattr(storage.config_file, "run_git", slow_once)

    assert _unusable(root) is None
    assert "had settings" in (_unusable(root) or "")


_LEFT_OVER = "storage:\n  intake_roots: []\n"


def test_what_an_older_run_leaves_in_an_emptied_file_is_the_empty_file(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    _key(monkeypatch, tmp_path)
    root = _store(tmp_path, yaml.safe_dump(_STORE_ONLY), committed=True)
    (root / "athenaeum.yaml").write_text(_LEFT_OVER, encoding="utf-8")

    assert main(["run", "--path", str(root)]) != 0
    assert "had settings" in "".join(capsys.readouterr())

    (root / "athenaeum.yaml").write_text(_HARMLESS + _LEFT_OVER, encoding="utf-8")
    for _ in range(2):
        assert main(["run", "--path", str(root)]) == 0


def test_what_an_older_run_leaves_stops_no_store_without_settings(tmp_path: Path) -> None:
    assert _unusable(_store(tmp_path, _LEFT_OVER, committed=True)) is None


def test_a_version_that_could_not_be_shown_once_is_asked_again(
    tmp_path: Path, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    _lose(root, "empty")
    real = storage.config_file.run_git
    failures = [True]

    def show_fails_once(*args: Any, **kwargs: Any) -> Any:
        if args[1] == "show" and failures:
            failures.pop()
            return subprocess.CompletedProcess([], 128, "", "fatal: unable to read")
        return real(*args, **kwargs)

    monkeypatch.setattr(storage.config_file, "run_git", show_fails_once)

    assert _unusable(root) is None
    assert "history of athenaeum.yaml could not be read" in caplog.text
    assert "had settings" in (_unusable(root) or "")


@pytest.mark.parametrize("how", ["empty", "deleted"])
def test_a_record_that_cannot_be_looked_at_is_not_read_as_no_record(
    tmp_path: Path, how: str
) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS))
    _write(root)
    _lose(root, how)
    folder = root / "wiki" / "_store"
    mode = folder.stat().st_mode
    folder.chmod(0)
    try:
        assert "cannot be told" in (_unusable(root) or "")
    finally:
        folder.chmod(mode)
    assert "had settings" in (_unusable(root) or "")  # the failed look was not kept


@pytest.mark.parametrize("left", ["", "half a li", "sections:\n"])
def test_a_record_whose_names_cannot_be_read_stands_for_every_section(
    tmp_path: Path, left: str
) -> None:
    root = _store(tmp_path, "auto_recall: false\nprivacy:\n")
    (root / "wiki" / "_store").mkdir()
    (root / _RECORD).write_text(left, encoding="utf-8")

    assert "`privacy:` is there and empty" in (_unusable(root) or "")


_BOTH = {"storage": {"adapters": {"mine": _private("mine")}}, "privacy": {"rules": [_RULE]}}


@pytest.mark.parametrize("command", [["run"], ["run", "--batch-mode"], ["session-end"]])
@pytest.mark.parametrize("record", [True, False])
def test_a_cut_file_that_a_sync_committed_still_stops(
    tmp_path: Path, command: list[str], record: bool, monkeypatch: Any, capsys: Any
) -> None:
    _key(monkeypatch, tmp_path)
    root = _store(tmp_path, yaml.safe_dump(_BOTH), committed=True)
    good = _git(root, "rev-parse", "HEAD")[:12]
    if record:
        _write(root)
    cut = yaml.safe_dump({"storage": _BOTH["storage"]}) + "privacy:\n"
    (root / "athenaeum.yaml").write_text(cut, encoding="utf-8")
    _git(root, "commit", "-q", "-am", "cut by a sync")

    assert main([*command, "--path", str(root)]) != 0

    reason = _unusable(root) or ""
    assert "`privacy:` is there and empty" in reason
    assert f"checkout {good} -- athenaeum.yaml" in reason


def test_what_an_older_run_leaves_with_a_linked_folder_is_the_empty_file(tmp_path: Path) -> None:
    root = _store(tmp_path, yaml.safe_dump(_STORE_ONLY), committed=True)
    left = "storage:\n  intake_roots:\n  - {link: raw/x, target: /nowhere/x}\n"
    (root / "athenaeum.yaml").write_text(left, encoding="utf-8")

    assert "had settings" in (_unusable(root) or "")


def test_the_record_is_made_with_the_first_page_and_committed_with_it(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _key(monkeypatch, tmp_path)
    root = _store(tmp_path, yaml.safe_dump(_STORE_ONLY), committed=True)
    raw = root / "raw" / "notes"
    raw.mkdir(parents=True)
    assert main(["run", "--path", str(root)]) == 0  # no page yet
    assert not (root / _RECORD).exists()

    note = "---\nuid: aaaa0001\ntype: concept\nname: Fern\n---\n\nThey print by hand.\n"
    (raw / "20260101T000000Z-aaaa0001.md").write_text(note, encoding="utf-8")
    assert main(["run", "--path", str(root)]) == 0

    assert list((root / "wiki").glob("*fern*.md"))
    assert _RECORD in _git(root, "ls-files").split()


@pytest.mark.parametrize("how", ["view", "transaction"])
def test_every_way_of_writing_a_page_makes_the_record(tmp_path: Path, how: str) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS))
    store = storage.facade_for(root, storage.load_config(root))
    page = b"---\nname: b\nuid: b1\n---\n\nb\n"
    if how == "view":
        storage.dir_view(root / "wiki").pages.put("b.md", page)
    else:
        with store.transaction() as txn:
            txn.put(storage.DEFAULT_ADAPTER_NAME, storage.Key("pages", "b.md"), page, expect=None)

    assert (root / _RECORD).exists()


_CONFLICT = "<<<<<<< HEAD\nsections: privacy\n=======\nsections: storage\n>>>>>>> theirs\n"


@pytest.mark.parametrize("section", ["privacy", "storage"])
def test_a_record_with_conflict_markers_loses_no_name(tmp_path: Path, section: str) -> None:
    root = _store(tmp_path, f"auto_recall: false\n{section}:\n")
    (root / "wiki" / "_store").mkdir()
    (root / _RECORD).write_text(_CONFLICT, encoding="utf-8")

    assert f"`{section}:` is there and empty" in (_unusable(root) or "")
    (root / "athenaeum.yaml").write_text(_HARMLESS, encoding="utf-8")
    _write(root)  # and stops nothing


def test_two_machines_with_a_record_merge_to_the_union() -> None:
    mine, theirs = b"x\nsections: privacy\n", b"x\nsections: access storage\n"
    merged = storage.local.merge_settings_records(mine, theirs)
    assert merged is not None
    assert merged.decode().splitlines()[-1] == "sections: access privacy storage"
    for path in (_RECORD, "_store/settings-seen"):
        assert sync_integrate._classify(path, ())[0] == "settings-record"


def test_one_old_version_that_cannot_be_shown_keeps_the_others(
    tmp_path: Path, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(_STORE_ONLY), encoding="utf-8")
    _git(root, "commit", "-q", "-am", "second")
    oldest = _git(root, "rev-list", "--max-parents=0", "HEAD").strip()
    _lose(root, "empty")
    real = storage.config_file.run_git

    def damaged(*args: Any, **kwargs: Any) -> Any:
        if args[1] == "show" and args[2].startswith(oldest):
            return subprocess.CompletedProcess([], 128, "", "fatal: unable to read")
        return real(*args, **kwargs)

    monkeypatch.setattr(storage.config_file, "run_git", damaged)

    assert "had settings" in (_unusable(root) or "")
    assert "history of athenaeum.yaml could not be read" in caplog.text


@pytest.mark.parametrize("record", [True, False])
@pytest.mark.parametrize("section", ["storage", "access"])
def test_every_section_cut_and_committed_still_stops(
    tmp_path: Path, section: str, record: bool
) -> None:
    both = {**_STORE_ONLY, "access": _SECTION["access"]}
    root = _store(tmp_path, yaml.safe_dump(both), committed=True)
    good = _git(root, "rev-parse", "HEAD")[:12]
    if record:
        storage.config_file.note_settings(root)
    kept = {name: value for name, value in both.items() if name != section}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(kept) + f"{section}:\n")
    _git(root, "commit", "-q", "-am", "cut by a sync")

    reason = _unusable(root) or ""

    assert f"`{section}:` is there and empty" in reason and f"checkout {good}" in reason


def _record_of(root: Path, names: str) -> None:
    (root / "wiki" / "_store").mkdir(exist_ok=True)
    (root / _RECORD).write_text(f"sections: {names}\n", encoding="utf-8")


def _two_machines(tmp_path: Path) -> tuple[Path, Path]:
    a = _store(tmp_path, _HARMLESS, committed=True)
    _git(a, "branch", "-M", "main")
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(a), str(bare)], check=True)
    _git(a, "remote", "add", "origin", str(bare))
    b = tmp_path / "b"
    subprocess.run(["git", "clone", "-q", str(bare), str(b)], check=True)
    for root in (a, b):
        _git(root, "config", "user.name", "t")
        _git(root, "config", "user.email", "t@example.com")
    (a / "wiki").mkdir(exist_ok=True)
    (b / "wiki").mkdir(exist_ok=True)
    return a, b


def _commit_and_push(root: Path, *, push: bool) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "record")
    if push:
        _git(root, "push", "-q", "origin", "main")


def test_a_sync_of_two_committed_records_keeps_both_names(tmp_path: Path) -> None:
    a, b = _two_machines(tmp_path)
    _record_of(a, "privacy")
    _commit_and_push(a, push=True)
    _record_of(b, "storage")
    _commit_and_push(b, push=False)

    result = sync_integrate.integrate_remote(b, "main", sync_integrate.SyncSettings())

    assert result.status == "merged", result
    assert storage.local.settings_record(b) == {"privacy", "storage"}


@pytest.mark.parametrize("tracked", [False, True])
def test_an_uncommitted_record_does_not_stop_a_pull(
    tmp_path: Path, tracked: bool, monkeypatch: Any
) -> None:
    _key(monkeypatch, tmp_path)
    a, b = _two_machines(tmp_path)
    if tracked:
        _record_of(a, "access")
        _commit_and_push(a, push=True)
        _git(b, "pull", "-q", "--ff-only")
    _record_of(a, "privacy access")
    _commit_and_push(a, push=True)
    _record_of(b, "storage access")

    with storage.settings_record_set_aside(b):
        _git(b, "pull", "-q", "--ff-only", "--autostash")

    assert _git(b, "rev-parse", "HEAD") == _git(a, "rev-parse", "HEAD")
    assert storage.local.settings_record(b) == {"privacy", "storage", "access"}
    assert _git(b, "diff", "--name-only", "--diff-filter=U") == ""


def test_a_run_with_pull_takes_in_the_other_machines_record(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _key(monkeypatch, tmp_path)
    a, b = _two_machines(tmp_path)
    _record_of(a, "privacy")
    _commit_and_push(a, push=True)
    _record_of(b, "storage")

    assert main(["run", "--pull", "--path", str(b)]) == 0

    assert storage.local.settings_record(b) == {"privacy", "storage"}
    assert _git(a, "rev-parse", "HEAD").strip() in _git(b, "rev-list", "HEAD")
