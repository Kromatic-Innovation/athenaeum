# SPDX-License-Identifier: Apache-2.0
"""``librarian.ingestion_gate_enabled`` is removed (athenaeum#3371).

An old configuration that still sets the key loads, and the auto-memory
phase is no longer skippable by it. Its removed-key notice expired in 0.35.0.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from athenaeum.storage import load_config
from tests._settings_modules import modules_with


def test_resolver_and_module_are_gone() -> None:
    assert modules_with("resolve_ingestion_gate_enabled") == []
    with pytest.raises(ImportError):
        __import__("athenaeum.ingestion_gate")


def test_old_config_still_loads(tmp_path: Path) -> None:
    """The removed-key notice expired in 0.35.0 (two minors after 0.33.0,
    CONTRIBUTING.md "Removed-key notices expire"); a config that still sets
    the key keeps loading."""
    (tmp_path / "athenaeum.yaml").write_text(
        yaml.safe_dump({"librarian": {"ingestion_gate_enabled": True}}), encoding="utf-8"
    )
    loaded = load_config(tmp_path)
    assert isinstance(loaded, dict)
