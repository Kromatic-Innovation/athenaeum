# SPDX-License-Identifier: Apache-2.0
"""Behaviour pins for config's on-disk reads and writes (athenaeum#3467).

``config`` reaches the filesystem only through ``athenaeum.storage.local``; these
pin that the observable behaviour did not change when it stopped using ``Path``
methods and ``atomic_io`` directly.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from athenaeum import config, config_core, dimension_admin, init, owner_page


@pytest.fixture(autouse=True)
def _umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


def test_a_directory_named_athenaeum_yaml_loads_defaults(tmp_path: Path) -> None:
    (tmp_path / "athenaeum.yaml").mkdir()
    assert config_core._load_config_from_disk(tmp_path) == config_core.parse_config(None, tmp_path)


def test_a_missing_file_loads_defaults(tmp_path: Path) -> None:
    assert config_core._load_config_from_disk(tmp_path) == config_core.parse_config(None, tmp_path)


def test_removed_keys_of_missing_or_unreadable_file_is_empty(tmp_path: Path) -> None:
    assert config_core.removed_config_keys_in_file(tmp_path) == []
    (tmp_path / "athenaeum.yaml").mkdir()
    assert config_core.removed_config_keys_in_file(tmp_path) == []
    (tmp_path / "athenaeum.yaml").rmdir()
    (tmp_path / "athenaeum.yaml").write_text("a: [unclosed\n")
    assert config_core.removed_config_keys_in_file(tmp_path) == []


def test_write_default_config_creates_then_never_touches(tmp_path: Path) -> None:
    path = init.write_default_config(tmp_path)
    assert path == tmp_path / "athenaeum.yaml"
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    path.write_text("mine: true\n")
    assert init.write_default_config(tmp_path) == path
    assert path.read_text() == "mine: true\n"


def test_write_default_config_leaves_a_directory_of_that_name_alone(tmp_path: Path) -> None:
    (tmp_path / "athenaeum.yaml").mkdir()
    assert init.write_default_config(tmp_path) == tmp_path / "athenaeum.yaml"
    assert (tmp_path / "athenaeum.yaml").is_dir()


def test_owner_and_dimension_writes_keep_an_existing_files_mode(tmp_path: Path) -> None:
    path = tmp_path / "athenaeum.yaml"
    path.write_text("# comment\n")
    path.chmod(0o640)
    assert owner_page.write_owner_config(tmp_path, uid="u1") is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    dimension_admin.write_dimensions_config(
        tmp_path, [{"name": "jurisdiction", "kind": "hierarchy"}]
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert path.read_text().startswith("# comment\n")


def test_owner_and_dimension_writes_create_a_missing_file_with_the_umask(tmp_path: Path) -> None:
    assert owner_page.write_owner_config(tmp_path, uid="u1") is True
    path = tmp_path / "athenaeum.yaml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert owner_page.write_owner_config(tmp_path, uid="u2") is False  # already set: no write


def test_default_provider_honours_an_explicit_binary_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.delenv("ATHENAEUM_CLAUDE_CLI_BIN", raising=False)
    assert init.default_llm_provider_for_new_config() == "api"
    stub = tmp_path / "claude-stub"
    stub.write_text("#!/bin/sh\n")  # not executable: an existing path still counts
    monkeypatch.setenv("ATHENAEUM_CLAUDE_CLI_BIN", str(stub))
    assert init.default_llm_provider_for_new_config() == "claude-cli"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert init.default_llm_provider_for_new_config() == "api"


def test_extra_intake_roots_inside_the_store_resolve_and_missing_are_dropped(
    tmp_path: Path,
) -> None:
    (tmp_path / "raw" / "auto-memory").mkdir(parents=True)
    (tmp_path / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n    - raw/missing\n"
    )
    assert config.resolve_extra_intake_roots(tmp_path) == [
        (tmp_path / "raw" / "auto-memory").resolve()
    ]


def test_write_default_config_still_refuses_a_missing_knowledge_root(tmp_path: Path) -> None:
    """``write_config`` creates parents; ``write_default_config`` never did."""
    from athenaeum.init import write_default_config

    missing = tmp_path / "absent"
    with pytest.raises(FileNotFoundError):
        write_default_config(missing)
    assert not missing.exists()
