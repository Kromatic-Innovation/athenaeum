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


def resolve_record(
    sensitivity_class: Any,
    record_id: Any,
    config: dict[str, Any] | None,
    knowledge_root: Path,
    *,
    class_read_policy_unrestricted: bool = True,
    vault_read_allowed: Any = None,
) -> str | None:
    """The value of one vault record through the facade's one read seam, or ``None``.

    The vault join (``store.vault.read``) for a one-off store on *knowledge_root*, for tests
    that check what a pointer resolves to. With *vault_read_allowed* (``vault -> bool``) the
    read is made as a request principal the vault grant is asked about; without it, as the
    command line (the install's owner). *class_read_policy_unrestricted* skips the class
    read-policy check, as the served store does.
    """
    import tempfile

    from athenaeum.request_context import RequestContext

    request = RequestContext(principal=("https://iss.example", "tester"), transport="mcp")
    with tempfile.TemporaryDirectory() as cache:
        store = open_store(
            config,
            knowledge_root,
            cache_dir=cache,
            vault_read_allowed=(
                None if vault_read_allowed is None else lambda _c, vault: vault_read_allowed(vault)
            ),
            class_read_policy_unrestricted=class_read_policy_unrestricted,
        )
        caller = Caller.system("cli") if vault_read_allowed is None else request
        with acting_as(caller):
            return store.vault.read(sensitivity_class, record_id)
