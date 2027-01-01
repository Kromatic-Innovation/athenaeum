# SPDX-License-Identifier: Apache-2.0
"""One process, one cache directory (athenaeum#3181)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access
from athenaeum.cli import main
from athenaeum.config_core import resolve_cache_dir
from athenaeum.storage import facade, facade_for


@pytest.mark.parametrize("before", [None, "elsewhere"], ids=["unset", "set"])
def test_serve_makes_its_cache_directory_the_one_of_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str | None
) -> None:
    from fastmcp import FastMCP

    if before is None:
        monkeypatch.delenv("ATHENAEUM_CACHE_DIR", raising=False)
    else:
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / before))
    held = os.environ.get("ATHENAEUM_CACHE_DIR")
    knowledge = tmp_path / "knowledge"
    assert main(["init", "--path", str(knowledge)]) == 0
    seen: list[Path] = []

    def run(self: Any, *args: Any, **kwargs: Any) -> None:
        seen.append(resolve_cache_dir())
        seen.append(facade_for(knowledge)._audit_cache_dir)

    monkeypatch.setattr(FastMCP, "run", run)
    monkeypatch.chdir(tmp_path)

    assert main(["serve", "--path", str(knowledge), "--cache-dir", "given"]) == 0

    assert seen == [tmp_path / "given"] * 2
    restored = os.environ.get("ATHENAEUM_CACHE_DIR") == held
    assert restored


def test_a_reopened_store_keeps_one_directory_for_both_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "first"))
    config: dict[str, Any] = {}
    store = facade.open_store(config, knowledge, authorizer=access.authorizer(config, knowledge))
    description = store._description
    assert description is not None
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "second"))

    reopened = facade._revive(description)

    for opened in (store, reopened):
        assert opened._cache_dir == opened._audit_cache_dir == tmp_path / "first"
        assert opened._authorizer._cache_dir == tmp_path / "first"
