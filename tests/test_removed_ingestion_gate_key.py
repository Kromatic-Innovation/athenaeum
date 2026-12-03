# SPDX-License-Identifier: Apache-2.0
"""``librarian.ingestion_gate_enabled`` is removed (athenaeum#3371).

An old configuration that still sets the key loads, is reported by the
removed-keys notice, and the auto-memory phase is no longer skippable by it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from athenaeum import config
from athenaeum._cmd_run import _warn_removed_config_keys
from athenaeum.storage import load_config

KEY = "librarian.ingestion_gate_enabled"


def test_key_is_in_removed_table() -> None:
    assert KEY in config._REMOVED_CONFIG_KEYS
    found = config.find_removed_config_keys({"librarian": {"ingestion_gate_enabled": True}})
    assert [k for k, _ in found] == [KEY]


def test_resolver_and_module_are_gone() -> None:
    assert not hasattr(config, "resolve_ingestion_gate_enabled")
    with pytest.raises(ImportError):
        __import__("athenaeum.ingestion_gate")


def test_old_config_loads_and_prints_notice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "athenaeum.yaml").write_text(
        yaml.safe_dump({"librarian": {"ingestion_gate_enabled": True}}), encoding="utf-8"
    )
    loaded = load_config(tmp_path)
    assert isinstance(loaded, dict)
    _warn_removed_config_keys(tmp_path)
    err = capsys.readouterr().err
    assert KEY in err
    assert "athenaeum#3371" in err
