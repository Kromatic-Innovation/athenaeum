# SPDX-License-Identifier: Apache-2.0
"""The store-rights slot: installed by the package root, and closed when it is not."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from athenaeum.storage import rights_slot, routing


def test_a_bare_storage_import_has_the_provider_and_loads_no_access_module() -> None:
    probe = (
        "import sys, athenaeum.storage\n"
        "from athenaeum.storage import rights_slot\n"
        "assert 'athenaeum.store_rights' not in sys.modules\n"
        "resolver = rights_slot.store_rights_resolver()\n"
        "assert resolver is sys.modules['athenaeum.store_rights']\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr


def test_the_write_guard_refuses_without_a_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rights_slot, "_provider", None)
    with pytest.raises(rights_slot.RightsNotInstalledError):
        routing.declared_compile_refusal(routing.DEFAULT_ADAPTER_NAME, {}, tmp_path)


def test_the_mount_check_refuses_without_a_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rights_slot, "_provider", None)
    config = {
        "storage": {
            "adapters": {
                "extra": {
                    "backing_store": "markdown",
                    "surface_root": "extra",
                    "corpus_policy": {"embedded": True},
                }
            }
        }
    }
    (tmp_path / "extra").mkdir()
    with pytest.raises(rights_slot.RightsNotInstalledError):
        routing.resolve_indexed_surfaces(tmp_path, config)
