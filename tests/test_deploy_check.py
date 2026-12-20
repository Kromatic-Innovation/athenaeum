# SPDX-License-Identifier: Apache-2.0
"""Tests for the installed-metadata vs pyproject version-drift check (athenaeum#685)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.deploy_check import (
    EXIT_CONFIG_REFUSING,
    EXIT_DRIFT,
    EXIT_IN_SYNC,
    EXIT_UNDETERMINED,
    DriftResult,
    VersionDriftError,
    check_live_config,
    check_version_drift,
    installed_version,
    main,
    pyproject_version,
)


def _write_pyproject(tree: Path, version: str | None) -> Path:
    tree.mkdir(parents=True, exist_ok=True)
    version_line = f'version = "{version}"\n' if version is not None else ""
    (tree / "pyproject.toml").write_text(
        '[project]\nname = "athenaeum"\n' + version_line, encoding="utf-8"
    )
    return tree


class TestReaders:
    def test_installed_version_matches_metadata(self) -> None:
        # The installed dist has a real version (the dev extra installs it).
        assert installed_version("athenaeum")

    def test_installed_version_missing_dist_raises_loudly(self) -> None:
        with pytest.raises(VersionDriftError, match="metadata not found"):
            installed_version("no-such-athenaeum-dist-xyz")

    def test_pyproject_version_reads_declared(self, tmp_path: Path) -> None:
        tree = _write_pyproject(tmp_path, "1.2.3")
        assert pyproject_version(tree) == "1.2.3"

    def test_pyproject_missing_file_raises_loudly(self, tmp_path: Path) -> None:
        with pytest.raises(VersionDriftError, match="cannot read"):
            pyproject_version(tmp_path)

    def test_pyproject_without_version_raises_loudly(self, tmp_path: Path) -> None:
        tree = _write_pyproject(tmp_path, None)
        with pytest.raises(VersionDriftError, match="no \\[project\\].version"):
            pyproject_version(tree)

    def test_pyproject_unparseable_raises_loudly(self, tmp_path: Path) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        (tmp_path / "pyproject.toml").write_text("this is = = not toml\n")
        with pytest.raises(VersionDriftError, match="cannot parse"):
            pyproject_version(tmp_path)


class TestDrift:
    def test_in_sync_when_installed_equals_declared(self, tmp_path: Path) -> None:
        installed = installed_version("athenaeum")
        tree = _write_pyproject(tmp_path, installed)
        result = check_version_drift(tree)
        assert result == DriftResult(installed=installed, declared=installed)
        assert result.in_sync is True

    def test_drift_when_declared_differs(self, tmp_path: Path) -> None:
        installed = installed_version("athenaeum")
        tree = _write_pyproject(tmp_path, installed + "-bumped")
        result = check_version_drift(tree)
        assert result.in_sync is False
        assert result.installed == installed
        assert result.declared == installed + "-bumped"

    def test_check_propagates_undetermined(self, tmp_path: Path) -> None:
        # A missing pyproject must raise, not silently pass as in-sync — the
        # exact failure this check exists to prevent (AC4).
        with pytest.raises(VersionDriftError):
            check_version_drift(tmp_path)


class TestMain:
    def test_main_in_sync_exit_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        installed = installed_version("athenaeum")
        _write_pyproject(tmp_path, installed)
        assert main([str(tmp_path)]) == EXIT_IN_SYNC
        assert "in-sync" in capsys.readouterr().out

    def test_main_drift_exit_10(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        installed = installed_version("athenaeum")
        _write_pyproject(tmp_path, installed + "-bumped")
        assert main([str(tmp_path)]) == EXIT_DRIFT
        assert "drift" in capsys.readouterr().err

    def test_main_undetermined_exit_20(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Missing pyproject → loud UNDETERMINED, not a silent pass.
        assert main([str(tmp_path)]) == EXIT_UNDETERMINED
        assert "UNDETERMINED" in capsys.readouterr().err

    def test_main_undetermined_on_missing_dist(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write_pyproject(tmp_path, "1.0.0")
        assert main([str(tmp_path), "--dist", "no-such-dist-xyz"]) == EXIT_UNDETERMINED
        assert "UNDETERMINED" in capsys.readouterr().err


class TestConfigCheck:
    """``--config-check``: the live athenaeum.yaml vs the current schema (athenaeum#3460)."""

    def _root(self, tmp_path: Path, yaml_text: str | None) -> Path:
        if yaml_text is not None:
            (tmp_path / "athenaeum.yaml").write_text(yaml_text, encoding="utf-8")
        return tmp_path

    def test_clean_config_exits_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self._root(tmp_path, "search_backend: fts5\nlibrarian:\n  retire: true\n")
        assert main(["--config-check", "--knowledge-root", str(root)]) == EXIT_IN_SYNC
        assert "config-ok" in capsys.readouterr().out

    def test_missing_config_exits_undetermined_naming_the_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["--config-check", "--knowledge-root", str(tmp_path)]) == EXIT_UNDETERMINED
        assert "cannot read config" in capsys.readouterr().err

    def test_a_storage_refusal_is_reported_as_undetermined_not_raised(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from athenaeum.storage import local

        def refuse(_root: object) -> str:
            raise local.LocalRefusal("config is not readable here")

        monkeypatch.setattr(local, "read_config", refuse)
        assert main(["--config-check", "--knowledge-root", str(tmp_path)]) == EXIT_UNDETERMINED
        err = capsys.readouterr().err
        assert "cannot read config" in err and "refused" in err

    def test_a_root_that_opens_no_store_is_still_checked(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """athenaeum#3919: when no store opens, the raw file is checked as a folder."""
        from athenaeum import storage

        def no_store(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("no store here")

        monkeypatch.setattr(storage, "facade_for", no_store)
        root = self._root(
            tmp_path, "librarian:\n  corrections:\n    sensitive_fields:\n      emails: pii\n"
        )
        assert main(["--config-check", "--knowledge-root", str(root)]) == EXIT_CONFIG_REFUSING
        assert f"is set in {root / 'athenaeum.yaml'}" in capsys.readouterr().err

    def test_refusing_removed_key_exits_30(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self._root(
            tmp_path, "librarian:\n  corrections:\n    sensitive_fields:\n      emails: pii\n"
        )
        assert main(["--config-check", "--knowledge-root", str(root)]) == EXIT_CONFIG_REFUSING
        err = capsys.readouterr().err
        assert "REFUSING" in err
        assert "librarian.corrections.sensitive_fields" in err
        assert "Delete it from athenaeum.yaml" in err

    @pytest.mark.parametrize(
        "yaml_text, key",
        [
            ("storage:\n  excluded_fields: {person: [emails]}\n", "storage.excluded_fields"),
            ("serve:\n  excluded_fields: on\n", "serve.excluded_fields"),
        ],
    )
    def test_other_refusing_keys_exit_30(
        self, tmp_path: Path, yaml_text: str, key: str, store: Any
    ) -> None:
        root = self._root(tmp_path, yaml_text)
        assert main(["--config-check", "--knowledge-root", str(root)]) == EXIT_CONFIG_REFUSING
        assert key in check_live_config(store).refusing[0][0]

    def test_ignored_removed_key_warns_but_exits_zero(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from athenaeum import config as config_mod

        # No ignored-only removed key is left in the table since 0.36.0, so
        # the test registers a stand-in one.
        monkeypatch.setitem(
            config_mod._REMOVED_CONFIG_KEYS, "librarian.example_removed_key", "test stand-in"
        )
        root = self._root(tmp_path, "librarian:\n  example_removed_key: true\n")
        assert main(["--config-check", "--knowledge-root", str(root)]) == EXIT_IN_SYNC
        captured = capsys.readouterr()
        assert "librarian.example_removed_key" in captured.err
        assert "WARN" in captured.err

    def test_unknown_key_warns_but_exits_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], store: Any
    ) -> None:
        root = self._root(tmp_path, "libarian:\n  retire: true\n")
        assert main(["--config-check", "--knowledge-root", str(root)]) == EXIT_IN_SYNC
        assert "libarian" in capsys.readouterr().err
        assert check_live_config(store).unknown == ["libarian"]

    def test_missing_config_is_undetermined(self, tmp_path: Path) -> None:
        assert main(["--config-check", "--knowledge-root", str(tmp_path)]) == EXIT_UNDETERMINED

    def test_non_mapping_config_is_undetermined(self, tmp_path: Path) -> None:
        root = self._root(tmp_path, "- just\n- a list\n")
        assert main(["--config-check", "--knowledge-root", str(root)]) == EXIT_UNDETERMINED

    def test_config_check_does_not_run_version_check(self, tmp_path: Path) -> None:
        # No pyproject.toml anywhere: the version check would be undetermined (20).
        root = self._root(tmp_path, "search_backend: fts5\n")
        assert main(["--config-check", "--knowledge-root", str(root), str(tmp_path / "x")]) == 0
