# SPDX-License-Identifier: Apache-2.0
"""Keep every storage-wave test off the real knowledge directory (athenaeum#3242)."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _storage_wave_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """Point HOME and every knowledge-root variable at a scratch directory.

    The acceptance tests call pipeline entry points that default to
    ``~/knowledge``. While those entry points still write through paths, a
    failing test must not touch the live corpus.
    """
    import os

    home = tmp_path_factory.mktemp("storage-wave-home")
    monkeypatch.setenv("HOME", str(home))
    for name in list(os.environ):
        if name.startswith("ATHENAEUM_") and name.endswith(("_ROOT", "_DIR", "_PATH")):
            monkeypatch.delenv(name)
