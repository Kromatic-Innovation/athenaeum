# SPDX-License-Identifier: Apache-2.0
"""The backend names resolve lazily from ``athenaeum.storage`` (athenaeum#3234)."""

from __future__ import annotations

import importlib
import subprocess
import sys

import pytest

from athenaeum import storage

BACKEND_NAMES = {
    "ANY": "athenaeum.storage.backend",
    "Backend": "athenaeum.storage.backend",
    "Capabilities": "athenaeum.storage.backend",
    "ConflictError": "athenaeum.storage.backend",
    "Key": "athenaeum.storage.backend",
    "Lease": "athenaeum.storage.backend",
    "Meta": "athenaeum.storage.backend",
    "NotFoundError": "athenaeum.storage.backend",
    "Page": "athenaeum.storage.backend",
    "FilesBackend": "athenaeum.storage.backends.files",
    "KNOWLEDGE_ROOT_LAYOUT": "athenaeum.storage.backends.files",
    "SURFACE_LAYOUT": "athenaeum.storage.backends.files",
    "MemoryBackend": "athenaeum.storage.backends.memory",
}


@pytest.mark.parametrize("name", sorted(BACKEND_NAMES))
def test_a_backend_name_is_the_one_its_module_defines(name: str) -> None:
    module = importlib.import_module(BACKEND_NAMES[name])
    assert getattr(storage, name) is getattr(module, name)
    assert name in storage.__all__


def test_every_name_the_package_lists_resolves() -> None:
    assert [n for n in storage.__all__ if not hasattr(storage, n)] == []


def test_asking_for_a_backend_name_does_not_import_routing_or_config() -> None:
    code = (
        "import sys\n"
        "from athenaeum.storage import MemoryBackend, FilesBackend, Key\n"
        "assert 'athenaeum.storage.routing' not in sys.modules\n"
        "assert 'athenaeum.config' not in sys.modules\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
