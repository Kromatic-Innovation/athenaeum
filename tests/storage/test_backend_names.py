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
        "assert 'athenaeum.config_core' not in sys.modules\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


#: The names athenaeum#3519 gives a home in ``athenaeum.storage`` (section 4 of the issue).
WAVE_NAMES = {
    "HistoryError": "athenaeum.storage.backends.gitexec",
    "WorkingTreeNotCleanError": "athenaeum.storage.backends.git",
    "HistoryMismatchError": "athenaeum.storage.backends.git",
    "PushResult": "athenaeum.storage.backends.git",
    "PullResult": "athenaeum.storage.backends.git",
    "PushFailureReason": "athenaeum.storage.backends.git",
    "Repository": "athenaeum.storage.backends.git",
    "repository": "athenaeum.storage.backends.git",
    "repository_root": "athenaeum.storage.backends.git",
    "has_repository": "athenaeum.storage.backends.git",
    "set_raw_hold": "athenaeum.storage.backends.git",
    "has_raw_hold": "athenaeum.storage.backends.git",
    "CapabilityError": "athenaeum.storage.facade",
    "run_lock": "athenaeum.storage.facade",
    "RunLock": "athenaeum.storage.runlock",
    "LockHeld": "athenaeum.storage.runlock",
    "release_all_leases": "athenaeum.storage.sync_lease",
    "LEASE_TAKEN": "athenaeum.storage.sync_lease",
    "LEASE_HELD": "athenaeum.storage.sync_lease",
    "LEASE_NOT_TAKEN": "athenaeum.storage.sync_lease",
    "ReadOnlySurfaceError": "athenaeum.storage.filestore",
    "register_known_commands": "athenaeum.storage.filestore",
    "Store": "athenaeum.storage.filestore",
    "StoreKey": "athenaeum.storage.filestore",
    "StoreConflictError": "athenaeum.storage.filestore",
    "FilesystemStore": "athenaeum.storage.filestore",
    "note_no_restore_point": "athenaeum.storage.filestore",
    "DEFERRED_REPORT_SECONDS": "athenaeum.storage.txn",
}


def test_wave_names_are_exported(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import athenaeum.storage.runlock
    from athenaeum.storage.backends.gitexec import GitCommandError, GitTimeoutError

    for name, home in sorted(WAVE_NAMES.items()):
        assert name in storage.__all__, name
        assert getattr(storage, name) is getattr(importlib.import_module(home), name), name
    assert storage.RunLock is athenaeum.storage.runlock.RunLock
    assert issubclass(GitCommandError, storage.HistoryError)
    assert issubclass(GitTimeoutError, storage.HistoryError)
    assert issubclass(GitCommandError, subprocess.CalledProcessError)
    error = storage.HistoryError("refused", returncode=3, stderr="why")
    assert (str(error), error.returncode, error.stderr) == ("refused", 3, "why")
    lock = storage.run_lock(tmp_path, wait=0)
    assert isinstance(lock, storage.RunLock)


def test_a_repository_from_the_package_is_gated_and_leased() -> None:
    # Asking the package for the handle loads the facade, which is what supplies the
    # authorization step and the lease: no lane can get an ungated handle by import order.
    code = (
        "import sys\n"
        "from athenaeum.storage import Repository, repository\n"
        "from athenaeum.storage.backends import git\n"
        "assert 'athenaeum.storage.facade' in sys.modules\n"
        "assert git._repository_gate is not None and git._repository_leases is not None\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
