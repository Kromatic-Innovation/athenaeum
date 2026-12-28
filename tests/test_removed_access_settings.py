# SPDX-License-Identifier: Apache-2.0
"""Removed access settings fail loudly with a pointer to the migration guide (athenaeum#3305).

``serve.audience``, ``librarian.writer_identity_enforced``,
``librarian.authority_grant_implications`` and the environment variables
``ATHENAEUM_AUDIENCE`` and ``ATHENAEUM_WRITER_IDENTITY_ENFORCED`` used to change
who could read what or which writer won. Ignoring a stale copy would change that
silently, so ``athenaeum serve``, ``athenaeum run``, ``athenaeum ingest-answers``,
``athenaeum recall``, ``athenaeum resolve-handles`` and ``athenaeum enumerate``
refuse to run while one is set; ``athenaeum access migrate`` reads the audience pin to
write the policy and does not refuse.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.cli import main
from athenaeum.config_core import (
    _REFUSING_REMOVED_CONFIG_KEYS,
    _REMOVED_CONFIG_KEY_RELEASES,
    _REMOVED_ENV_VARS,
    find_refusing_removed_config_keys,
    format_removed_access_refusal,
    removed_access_settings,
)

GUIDE = "docs/guides/access-migration.md"

YAML_SETTINGS: dict[str, dict[str, Any]] = {
    "serve.audience": {"serve": {"audience": ["ops"]}},
    "librarian.writer_identity_enforced": {"librarian": {"writer_identity_enforced": True}},
    "librarian.authority_grant_implications": {
        "librarian": {"authority_grant_implications": {"admin": ["editor"]}}
    },
}
PAGE_MARKER = "CONFIDENTIAL-PAGE-MARKER"
ENV_SETTINGS = {
    "ATHENAEUM_AUDIENCE": "ops",
    "ATHENAEUM_WRITER_IDENTITY_ENFORCED": "1",
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*ENV_SETTINGS, "KNOWLEDGE_RAW_PATH", "KNOWLEDGE_WIKI_PATH"):
        monkeypatch.delenv(name, raising=False)


def _root(tmp_path: Path, config: dict[str, Any] | None = None) -> Path:
    root = tmp_path / "kb"
    for sub in ("wiki", "raw"):
        (root / sub).mkdir(parents=True)
    (root / "wiki" / "_pending_questions.md").write_text("# Pending\n", encoding="utf-8")
    # A page the removed audience pin used to withhold from a restricted caller.
    (root / "wiki" / "secret-page.md").write_text(
        "---\nname: Secret Page\ntype: person\naccess: confidential\n---\n"
        f"{PAGE_MARKER} zebrafish\n",
        encoding="utf-8",
    )
    if config is not None:
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return root


def _serve(root: Path) -> list[str]:
    return ["serve", "--path", str(root)]


def _run(root: Path) -> list[str]:
    return ["run", "--knowledge-root", str(root), "--dry-run"]


def _ingest(root: Path) -> list[str]:
    return ["ingest-answers", "--path", str(root)]


def _recall(root: Path) -> list[str]:
    return ["recall", "zebrafish", "--path", str(root)]


def _resolve_handles(root: Path) -> list[str]:
    handles = root.parent / "handles.txt"
    handles.write_text("someone@example.com\n", encoding="utf-8")
    return ["resolve-handles", "--path", str(root), "--file", str(handles)]


def _enumerate(root: Path) -> list[str]:
    return ["enumerate", "--type", "person", "--path", str(root)]


COMMANDS: list[tuple[str, Callable[[Path], list[str]]]] = [
    ("serve", _serve),
    ("run", _run),
    ("ingest-answers", _ingest),
    # The read commands that resolved the audience pin before athenaeum#3305: with the
    # filter gone they would otherwise return the pages the pin withheld.
    ("recall", _recall),
    ("resolve-handles", _resolve_handles),
    ("enumerate", _enumerate),
]


class TestHelper:
    def test_nothing_set_is_empty(self) -> None:
        assert removed_access_settings({}, {}) == []
        assert removed_access_settings(None, {}) == []

    @pytest.mark.parametrize("key", sorted(YAML_SETTINGS))
    def test_each_yaml_key_is_found_whatever_its_value(self, key: str) -> None:
        found = removed_access_settings(YAML_SETTINGS[key], {})
        assert [name for name, _ in found] == [key]
        assert GUIDE in found[0][1]

    @pytest.mark.parametrize("name", sorted(ENV_SETTINGS))
    @pytest.mark.parametrize("value", ["1", "", "off"])
    def test_each_env_var_is_found_whatever_its_value(self, name: str, value: str) -> None:
        found = removed_access_settings({}, {name: value})
        assert [n for n, _ in found] == [name]
        assert GUIDE in found[0][1]

    def test_the_refusal_text_names_every_setting_and_the_guide(self) -> None:
        found = removed_access_settings(
            {"serve": {"audience": ["ops"]}}, {"ATHENAEUM_WRITER_IDENTITY_ENFORCED": "1"}
        )
        text = format_removed_access_refusal(found)
        assert "`serve.audience`" in text
        assert "`ATHENAEUM_WRITER_IDENTITY_ENFORCED`" in text
        assert GUIDE in text

    @pytest.mark.parametrize("key", sorted(YAML_SETTINGS))
    def test_each_yaml_key_is_a_refusing_never_expiring_removed_key(self, key: str) -> None:
        from athenaeum.config_core import _NEVER_EXPIRING_REMOVED_CONFIG_KEYS

        assert key in _REFUSING_REMOVED_CONFIG_KEYS
        assert key in _NEVER_EXPIRING_REMOVED_CONFIG_KEYS
        assert key in _REMOVED_CONFIG_KEY_RELEASES
        assert [k for k, _ in find_refusing_removed_config_keys(YAML_SETTINGS[key])] == [key]

    @pytest.mark.parametrize("name", sorted(ENV_SETTINGS))
    def test_each_env_var_is_a_removed_env_var_naming_the_guide(self, name: str) -> None:
        assert GUIDE in _REMOVED_ENV_VARS[name]


@pytest.mark.parametrize("command,argv", COMMANDS, ids=[c for c, _ in COMMANDS])
class TestCommandsRefuse:
    @pytest.mark.parametrize("key", sorted(YAML_SETTINGS))
    def test_a_removed_yaml_key_refuses(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        command: str,
        argv: Callable[[Path], list[str]],
        key: str,
    ) -> None:
        root = _root(tmp_path, YAML_SETTINGS[key])
        assert main(argv(root)) == 1
        captured = capsys.readouterr()
        assert f"`{key}`" in captured.err
        assert GUIDE in captured.err
        assert captured.out == ""
        assert PAGE_MARKER not in captured.out + captured.err

    @pytest.mark.parametrize("name", sorted(ENV_SETTINGS))
    def test_a_removed_env_var_refuses(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        command: str,
        argv: Callable[[Path], list[str]],
        name: str,
    ) -> None:
        root = _root(tmp_path, {})
        monkeypatch.setenv(name, ENV_SETTINGS[name])
        assert main(argv(root)) == 1
        captured = capsys.readouterr()
        assert f"`{name}`" in captured.err
        assert GUIDE in captured.err
        assert captured.out == ""
        assert PAGE_MARKER not in captured.out + captured.err

    def test_a_refusal_writes_nothing(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        command: str,
        argv: Callable[[Path], list[str]],
    ) -> None:
        root = _root(tmp_path, YAML_SETTINGS["serve.audience"])
        before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
        assert main(argv(root)) == 1
        capsys.readouterr()
        assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


class TestMigrateStillReadsTheOldSettings:
    def test_migrate_does_not_refuse_the_audience_pin(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _root(tmp_path, YAML_SETTINGS["serve.audience"])
        assert main(["access", "migrate", "--path", str(root)]) == 0
        captured = capsys.readouterr()
        assert "access migrate plan" in captured.out
        assert "refusing to run" not in captured.err

    def test_migrate_does_not_refuse_the_env_pin(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        root = _root(tmp_path, YAML_SETTINGS["serve.audience"])
        monkeypatch.setenv("ATHENAEUM_AUDIENCE", "ops")
        assert main(["access", "migrate", "--path", str(root)]) == 0
        assert "refusing to run" not in capsys.readouterr().err


class TestGuideListsTheRemovedSettings:
    def test_the_guide_names_each_removed_setting(self) -> None:
        text = (Path(__file__).resolve().parents[1] / GUIDE).read_text(encoding="utf-8")
        for name in (*YAML_SETTINGS, *ENV_SETTINGS):
            assert f"`{name}`" in text or name.split(".")[-1] in text, name
