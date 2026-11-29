# SPDX-License-Identifier: Apache-2.0
"""Shared builders for the facade tests (athenaeum#3237)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import local
from athenaeum.storage.authz import Decision
from athenaeum.storage.facade import StorageFacade, open_store


@pytest.fixture(autouse=True)
def _store_locations() -> Any:
    local._reset_store_locations()
    yield
    local._reset_store_locations()


@pytest.fixture
def as_owner() -> Any:
    """Run the test as the install's owner (``system:cli``), who may read vaults."""
    with acting_as(Caller.system("cli")):
        yield


class RecordingAuthorizer:
    """Allows or denies by a rule and records every question."""

    def __init__(self, deny: set[tuple[str, str]] | None = None, deny_all: bool = False) -> None:
        self.deny = deny or set()
        self.deny_all = deny_all
        self.asked: list[tuple[Any, str, str]] = []

    def check(self, caller: Any, op: str, location: str) -> Decision:
        self.asked.append((caller, op, location))
        if self.deny_all or (op, location) in self.deny:
            return Decision.deny("test denial")
        return Decision.allow()


VAULT_CONFIG: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {
            "vault": {
                "backend": "memory",
                "surface_root": "vault",
                "sensitive": True,
                "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
            }
        },
        "mapping": {"secret": "vault"},
    }
}


def facade(tmp_path: Path, config: dict[str, Any] | None = None, **kw: Any) -> StorageFacade:
    root = tmp_path / "knowledge"
    cache = tmp_path / "cache"
    return open_store(
        config if config is not None else {"storage": {"history": "none"}},
        root,
        create=True,
        cache_dir=cache,
        **kw,
    )
