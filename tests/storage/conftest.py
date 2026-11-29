# SPDX-License-Identifier: Apache-2.0
"""Shared fixtures for the storage tests."""

from __future__ import annotations

import pytest

from athenaeum.storage.backends import files as files_mod

#: Modules that run the shared conformance suite against the files and git backends.
_CONFORMANCE_MODULES = frozenset({"test_backend_conformance", "test_git_backend"})


@pytest.fixture(autouse=True)
def _pin_the_racy_clock(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``FilesBackend.list`` on one token form for the whole test.

    A freshly written file is racily clean and listed with the strong token;
    after the window it is listed with the stat token. The conformance suite
    diffs listings taken a few milliseconds apart, so on a loaded machine that
    one-time form change would fail it at random. A clock pinned to zero puts
    every file inside the window (its timestamps are in the future), so every
    listing uses the strong token. ``test_files_backend`` tests the window
    itself and keeps the real clock.
    """
    if request.module.__name__.rsplit(".", 1)[-1] in _CONFORMANCE_MODULES:
        monkeypatch.setattr(files_mod, "_now_ns", lambda: 0)
