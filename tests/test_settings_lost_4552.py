# SPDX-License-Identifier: Apache-2.0
"""A store that had settings does not go on with the defaults without them (athenaeum#4552)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import storage
from athenaeum._cli_shared import _refuse_unusable_config
from athenaeum.cli import main
from athenaeum.config_core import ConfigFileError, UnusableConfig
from athenaeum.search import FTS5Backend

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
    assert f"git -C {root} checkout {head} -- athenaeum.yaml" in reason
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
    root = _store(tmp_path, settings, committed=True)
    _write(root)
    assert not (root / _RECORD).exists()
    _lose(root, "empty")
    if settings in (None, ""):
        assert _unusable(root) is None
        _write(root)


_COMMANDS = [["run", "--dry-run"], ["run"], ["run", "--batch"], ["reindex"]]


@pytest.mark.parametrize("command", _COMMANDS)
def test_the_commands_stop_and_the_harmless_key_lets_them_go_on(
    tmp_path: Path, command: list[str], capsys: pytest.CaptureFixture[str], monkeypatch: Any
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _store(tmp_path, yaml.safe_dump(_SETTINGS), committed=True)
    head = _git(root, "rev-parse", "HEAD")
    for how in ("empty", "deleted"):
        _lose(root, how)
        assert main([*command, "--path", str(root)]) != 0
        assert "had settings" in "".join(capsys.readouterr())
        assert _git(root, "rev-parse", "HEAD") == head  # the loss is not committed

    (root / "athenaeum.yaml").write_text(_HARMLESS, encoding="utf-8")

    assert _unusable(root) is None
    main([*command, "--path", str(root)])
    assert "had settings" not in "".join(capsys.readouterr())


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
