# SPDX-License-Identifier: Apache-2.0
"""One facade over files, git and memory locations at once (athenaeum#3237)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage.backend import Key
from athenaeum.storage.backends.files import FilesBackend
from athenaeum.storage.backends.git import GitBackend
from athenaeum.storage.backends.memory import MemoryBackend
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME, Ref
from tests.storage.facade_support import (  # noqa: F401
    VAULT_CONFIG,
    _store_locations,
    as_owner,
    facade,
)

pytestmark = pytest.mark.usefixtures("as_owner")

MIXED: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {
            "vault": {
                "backend": "memory",
                "surface_root": "vault",
                "sensitive": True,
                "corpus_policy": {},
            },
            "tracked": {
                "backend": "git",
                "surface_root": "tracked",
                "history": "git",
                "corpus_policy": {},
            },
            "plain": {"backend": "files", "surface_root": "plain", "corpus_policy": {}},
        },
        "mapping": {"secret": "vault", "tracked_type": "tracked", "plain_type": "plain"},
    }
}


def test_main_on_files_with_a_vault_on_memory_round_trips_a_routed_field(tmp_path: Path) -> None:
    store = facade(tmp_path, VAULT_CONFIG)
    backends = {n: type(store._locations[n].backend) for n in store.locations()}
    assert backends[DEFAULT_ADAPTER_NAME] is FilesBackend
    assert backends["vault"] is MemoryBackend
    versions = store.pages.put("p.md", b"the email", page_type="secret")
    assert set(versions) == {"vault"}
    assert store.pages.read("p.md", page_type="secret") == b"the email"
    assert store.pages.stat("p.md", page_type="secret").key == Key("pages", "p.md")
    # nothing of it is on disk
    assert not any(p.name == "p.md" for p in tmp_path.rglob("*"))
    # an unrouted page goes to the files location
    store.pages.put("w.md", b"wiki")
    assert (tmp_path / "knowledge" / "wiki" / "w.md").read_bytes() == b"wiki"
    assert {(i.location, i.meta.key.name) for i in store.pages.list()} == {
        ("vault", "p.md"),
        (DEFAULT_ADAPTER_NAME, "w.md"),
    }


def test_files_git_and_memory_locations_coexist(tmp_path: Path) -> None:
    store = facade(tmp_path, MIXED)
    kinds = {n: type(store._locations[n].backend) for n in store.locations()}
    assert kinds["tracked"] is GitBackend
    assert kinds["plain"] is FilesBackend
    assert kinds["vault"] is MemoryBackend
    for page_type in ("secret", "tracked_type", "plain_type"):
        store.pages.put("x.md", page_type.encode(), page_type=page_type)
        assert store.pages.read("x.md", page_type=page_type) == page_type.encode()
    assert store.sync_locations() == ()
    assert store.capabilities("tracked").history is True  # type: ignore[attr-defined]
    store.history("tracked").commit([Key("pages", "x.md")], "add")
    assert store.history("tracked").head()


def test_sync_locations_filters_by_read_only(tmp_path: Path) -> None:
    store = facade(tmp_path, MIXED)
    assert store.sync_locations(read_only=True) == ()
    assert store.sync_locations(read_only=False) == ()


def test_move_stays_inside_one_location(tmp_path: Path) -> None:
    store = facade(tmp_path, MIXED)
    store.pages.put("a.md", b"1")
    store.move(Ref("pages", "a.md"), Ref("pages", "b.md"))
    assert store.pages.read("b.md") == b"1"
    with pytest.raises(Exception):
        store.pages.read("a.md")
    store.pages.put("c.md", b"2", location="vault")
    with pytest.raises(ValueError):
        store.move(Ref("pages", "c.md", location="vault"), Ref("pages", "c.md"))


def test_erase_deletes_and_tells_every_cache(tmp_path: Path) -> None:
    store = facade(tmp_path, VAULT_CONFIG)
    told: list[Ref] = []
    store.register_cache_invalidator(told.append)
    store.pages.put("p.md", b"x", page_type="secret")
    ref = Ref("pages", "p.md", "secret")
    assert store.erase(ref) == 1
    assert told == [ref]
    assert store.pages.stat("p.md", page_type="secret") is None


def test_erase_refuses_a_non_purgeable_location(tmp_path: Path) -> None:
    config = {
        "storage": {
            "history": "none",
            "adapters": {
                "keep": {
                    "backend": "memory",
                    "surface_root": "k",
                    "purgeable": False,
                    "corpus_policy": {},
                }
            },
            "mapping": {"kept": "keep"},
        }
    }
    store = facade(tmp_path, config)
    store.pages.put("p.md", b"x", page_type="kept")
    with pytest.raises(ValueError, match="non-purgeable"):
        store.erase(Ref("pages", "p.md", "kept"))
    assert store.pages.read("p.md", page_type="kept") == b"x"


def test_ledger_and_queue_helpers_append_and_list(tmp_path: Path) -> None:
    store = facade(tmp_path)
    store.ledgers.append("_events.jsonl", b'{"a":1}\n')
    store.ledgers.append("_events.jsonl", b'{"a":2}\n')
    assert store.ledgers.read("_events.jsonl") == b'{"a":1}\n{"a":2}\n'
    store.state.put("_x.json", b"{}")
    store.config.put("athenaeum.yaml", b"a: 1\n")
    store.quarantine.put("q.md", b"x")
    store.raw.put("in/a.txt", b"x")
    assert [i.meta.key.name for i in store.raw.list("in")] == ["in/a.txt"]
    assert store.queue.list() == []
