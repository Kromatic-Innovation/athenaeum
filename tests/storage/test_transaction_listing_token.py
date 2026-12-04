"""A transaction accepts the cheaper version token a listing reports (athenaeum#3666)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.init import init_knowledge_dir
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import txn as txn_mod
from athenaeum.storage.backends import files as files_backend

HISTORIES = ["none", "git"]


@pytest.fixture(params=HISTORIES)
def store(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> storage.StorageFacade:
    root = tmp_path / "knowledge"
    init_knowledge_dir(root, history=request.param)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    # Every file counts as aged: no sleep, the racily-clean window is the only clock.
    monkeypatch.setattr(files_backend, "RACY_WINDOW_NS", 0)
    with acting_as(RequestContext.system("cli")):
        yield storage.facade_for(root)


def _aged_listing(store: storage.StorageFacade, name: str) -> tuple[str, str]:
    store.state.put(name, b"one\n", expect=None)
    (listed,) = store.state.list(name)
    assert listed.meta.version.startswith("stat:")
    assert listed.meta.version != store.state.stat(name).version
    return listed.location, listed.meta.version


def test_a_transaction_delete_accepts_an_aged_listing_token(store: storage.StorageFacade) -> None:
    location, token = _aged_listing(store, "_t_a.json")
    txn = store.transaction()
    txn.delete(location, storage.Key("state", "_t_a.json"), expect=token)
    txn.commit()
    assert store.state.stat("_t_a.json") is None


def test_a_transaction_move_accepts_an_aged_listing_token(store: storage.StorageFacade) -> None:
    location, token = _aged_listing(store, "_t_a.json")
    txn = store.transaction()
    txn.move(
        location, storage.Key("state", "_t_a.json"), storage.Key("state", "_t_b.json"), expect=token
    )
    txn.commit()
    assert store.state.stat("_t_a.json") is None
    assert store.state.stat("_t_b.json") is not None


def test_a_transaction_put_accepts_an_aged_listing_token(store: storage.StorageFacade) -> None:
    location, token = _aged_listing(store, "_t_a.json")
    txn = store.transaction()
    txn.put(location, storage.Key("state", "_t_a.json"), b"two\n", expect=token)
    txn.commit()
    assert store.state.read("_t_a.json") == b"two\n"


def test_a_transaction_still_refuses_a_listing_token_once_the_object_changed(
    store: storage.StorageFacade,
) -> None:
    location, token = _aged_listing(store, "_t_a.json")
    store.state.put("_t_a.json", b"changed\n", expect=store.state.stat("_t_a.json").version)
    txn = store.transaction()
    txn.delete(location, storage.Key("state", "_t_a.json"), expect=token)
    with pytest.raises(txn_mod.TransactionConflict):
        txn.commit()
    assert store.state.read("_t_a.json") == b"changed\n"
