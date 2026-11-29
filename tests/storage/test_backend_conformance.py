# SPDX-License-Identifier: Apache-2.0
"""Run :class:`BackendConformanceTests` against every backend, twice (athenaeum#3234).

Once with the backend's own fast paths, and once through ``RequiredOnly``,
which hides every optional method so each helper in ``storage.backend`` runs
its emulation over ``read``, ``stat``, ``list``, ``put`` and ``delete``.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from athenaeum.storage.backend import Backend
from athenaeum.storage.backends.files import (
    KNOWLEDGE_ROOT_LAYOUT,
    FilesBackend,
)
from athenaeum.storage.backends.memory import MemoryBackend
from athenaeum.storage.conformance import BackendConformanceTests, RequiredOnly
from tests.store_fakes import InMemoryStore


class TestMemoryBackend(BackendConformanceTests):
    def make_backend(self) -> Backend:
        return MemoryBackend()


class TestMemoryBackendEmulated(TestMemoryBackend):
    def make_backend(self) -> Backend:
        return RequiredOnly(super().make_backend())


#: Names each files-backend namespace accepts, as ``(prefix, suffix)``.
FILES_VOCAB = {
    "pages": ("", ".md"),
    "queue": ("_q/", ".md"),
    "ledgers": ("_verdicts/", ""),
    "state": ("_fold_evidence/", ""),
    "config": ("wiki/_schema/", ""),
    "quarantine": ("", ""),
    "raw": ("", ""),
}


class _FilesBase(BackendConformanceTests):
    vocab = FILES_VOCAB

    def make_backend(self) -> Backend:
        self._tmp = tempfile.TemporaryDirectory()
        return FilesBackend(Path(self._tmp.name) / "knowledge", KNOWLEDGE_ROOT_LAYOUT)

    def teardown_method(self, method: object = None) -> None:
        self._tmp.cleanup()


class _EmulatedMixin:
    def make_backend(self) -> Backend:
        return RequiredOnly(super().make_backend())  # type: ignore[misc]


class TestFilesPagesRaw(_FilesBase):
    namespaces = ("pages", "raw")


class TestFilesPagesRawEmulated(_EmulatedMixin, TestFilesPagesRaw):
    pass


class TestFilesQueueLedgers(_FilesBase):
    namespaces = ("queue", "ledgers")


class TestFilesQueueLedgersEmulated(_EmulatedMixin, TestFilesQueueLedgers):
    pass


class TestFilesStateConfig(_FilesBase):
    namespaces = ("state", "config")


class TestFilesStateConfigEmulated(_EmulatedMixin, TestFilesStateConfig):
    pass


class TestFilesQuarantineState(_FilesBase):
    namespaces = ("quarantine", "state")


class TestFilesQuarantineStateEmulated(_EmulatedMixin, TestFilesQuarantineState):
    pass


class TestFilesRawLedgers(_FilesBase):
    namespaces = ("raw", "ledgers")


class TestFilesRawLedgersEmulated(_EmulatedMixin, TestFilesRawLedgers):
    pass


class TestDualFake(BackendConformanceTests):
    """The test fake in ``tests/store_fakes.py`` meets the new protocol too."""

    def make_backend(self) -> Backend:
        return InMemoryStore()  # type: ignore[return-value]


class TestDualFakeEmulated(TestDualFake):
    def make_backend(self) -> Backend:
        return RequiredOnly(super().make_backend())


def test_the_emulated_runs_really_hide_the_fast_paths() -> None:
    wrapped = RequiredOnly(MemoryBackend())
    assert not any(
        getattr(wrapped.capabilities, name)
        for name in (
            "read_many",
            "read_stream",
            "append",
            "move",
            "lease",
            "fenced_writes",
            "changes",
        )
    )
    for hidden in ("read_many", "read_stream", "append", "move", "changes"):
        assert not hasattr(wrapped, hidden)


def test_the_native_runs_declare_their_fast_paths() -> None:
    assert MemoryBackend().capabilities.read_many
    assert MemoryBackend().capabilities.changes
    files = FilesBackend("unused").capabilities
    assert (files.read_many, files.read_stream, files.append, files.move) == (True,) * 4
