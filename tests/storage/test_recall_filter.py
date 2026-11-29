# SPDX-License-Identifier: Apache-2.0
"""Facade recall is checked per location (athenaeum#3237)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage import local
from athenaeum.storage.facade import CapabilityError
from tests.storage.facade_support import RecordingAuthorizer, _store_locations, facade  # noqa: F401

CONFIG: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {
            "shared": {
                "backend": "memory",
                "surface_root": "shared",
                "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": False},
            },
        },
    }
}


class Engine:
    """Returns hits from every surface, whatever it was asked for."""

    def __init__(self) -> None:
        self.seen: dict[str, Any] = {}

    def query(
        self, query: str, *, locations: tuple[str, ...], index: Any, vectors: Any, **options: Any
    ) -> list[Any]:
        self.seen = {
            "query": query,
            "locations": locations,
            "index": index,
            "vectors": vectors,
            "options": options,
        }
        return [
            {"id": 1, "surface": "wiki"},
            {"id": 2, "surface": "shared"},
            {"id": 3, "surface": "elsewhere"},
            {"id": 4, "surface": "excluded"},
        ]


class Selective(RecordingAuthorizer):
    def __init__(self, unreadable: str) -> None:
        super().__init__(deny={("recall", unreadable)})


def test_recall_drops_hits_from_an_unreadable_location(tmp_path: Path) -> None:
    engine = Engine()
    store = facade(tmp_path, CONFIG, authorizer=Selective("shared"))
    store.register_index(engine)
    hits = store.recall("q", limit=5)
    assert [h["id"] for h in hits] == [1]
    assert engine.seen["locations"] == ("wiki-markdown-embedded",)
    assert engine.seen["options"] == {"limit": 5}


def test_recall_keeps_hits_from_every_readable_location_and_drops_unknown_surfaces(
    tmp_path: Path,
) -> None:
    engine = Engine()
    store = facade(tmp_path, CONFIG)
    store.register_index(engine)
    assert [h["id"] for h in store.recall("q")] == [1, 2]  # excluded is not recallable
    assert set(engine.seen["locations"]) == {"wiki-markdown-embedded", "shared"}


def test_recall_hands_the_engine_the_local_index_and_a_handoff(tmp_path: Path) -> None:
    engine = Engine()
    store = facade(tmp_path, CONFIG)
    store.register_index(engine)
    store.recall("q")
    assert isinstance(engine.seen["index"], sqlite3.Connection)
    assert isinstance(engine.seen["vectors"], local.Handoff)
    assert (tmp_path / "cache" / "wiki-index.db").exists()


def test_recall_with_nothing_readable_does_not_call_the_engine(tmp_path: Path) -> None:
    engine = Engine()
    store = facade(tmp_path, CONFIG, authorizer=RecordingAuthorizer(deny_all=True))
    store.register_index(engine)
    assert store.recall("q") == []
    assert engine.seen == {}


def test_recall_without_an_engine_is_a_capability_error(tmp_path: Path) -> None:
    with pytest.raises(CapabilityError):
        facade(tmp_path).recall("q")


def test_hits_as_objects_are_filtered_by_their_surface_attribute(tmp_path: Path) -> None:
    class Hit:
        def __init__(self, surface: str) -> None:
            self.surface = surface

    class ObjEngine:
        def query(self, query: str, **kw: Any) -> list[Hit]:
            return [Hit("wiki"), Hit("nowhere")]

    store = facade(tmp_path)
    store.register_index(ObjEngine())  # type: ignore[arg-type]
    assert [h.surface for h in store.recall("q")] == ["wiki"]
