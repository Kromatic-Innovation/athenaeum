# SPDX-License-Identifier: Apache-2.0
"""A page is read redacted or unredacted, and the store reinserts values (athenaeum#3664).

A reader never fetches a withheld value itself: it asks ``store.vault.read_page`` for a
page. Unredacted, the store finds each record from the page's own type and uid, falls
back to the location older stores keep it at, and answers every refusal by leaving the
pointer in place. A reader locates contact records through ``records_root_for_read``,
never by building the location.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import screen
from athenaeum.storage.backend import Key
from tests.storage.facade_support import _store_locations, facade  # noqa: F401
from tests.storage.test_screening import NOTE, ROUTED, SentinelClassifier, config
from tests.store_support import unopened_store

ALICE = RequestContext(principal=("https://iss.example", "alice"), transport="mcp")
BOB = RequestContext(principal=("https://iss.example", "bob"), transport="mcp")
UID = "0123abcd"
FM = {"type": "person", "uid": UID}


def _cfg() -> dict[str, Any]:
    cfg = config()
    cfg["sensitivity"] = {
        "classes": {
            "pii": {
                "recognizers": ["email"],
                "read_policy": {"access": "personal", "audience": ["reader"]},
            }
        }
    }
    return cfg


def _world(tmp_path: Path) -> tuple[Any, str, str]:
    store = facade(
        tmp_path,
        _cfg(),
        classifier=SentinelClassifier(),
        vault_read_allowed=lambda caller, location: caller == ALICE,
        class_read_policy_unrestricted=True,
    )
    with acting_as(RequestContext.system("cli")):
        store.pages.put("p.md", NOTE.encode())
        text = store.pages.read("p.md").decode()
    match = re.search(r"\[sensitive:pii:([0-9a-f]{32}) [^\]]*\]", text)
    assert match and ROUTED not in text
    return store, text, match.group(1)


def _move_to_owner(store: Any, record_id: str, owner: screen.PageOwner) -> None:
    backend = store._locations["vault"].backend
    old = screen.unowned_record_key("pii", record_id)
    data = backend.read(old)
    backend.put(screen.owner_record_key(owner, record_id), data)
    backend.delete(old)
    assert isinstance(old, Key)


def test_owner_of_reads_the_page_not_the_pointer() -> None:
    assert screen.owner_of(FM) == screen.PageOwner("person", UID)
    assert screen.owner_of({"type": "person"}) is None
    assert screen.owner_of({"type": "../x", "uid": UID}) is None
    assert screen.owner_of({"type": "person", "uid": "ZZ"}) is None
    assert screen.owner_of(None) is None


def test_redacted_read_is_the_body_as_stored(tmp_path: Path) -> None:
    store, text, _ = _world(tmp_path)
    with acting_as(ALICE):
        assert store.vault.read_page(text, FM, unredacted=False) == text


def test_unredacted_read_reinserts_for_an_entitled_caller_only(tmp_path: Path) -> None:
    store, text, _ = _world(tmp_path)
    with acting_as(ALICE):
        assert ROUTED in store.vault.read_page(text, FM, unredacted=True)
    with acting_as(BOB):
        assert store.vault.read_page(text, FM, unredacted=True) == text


def test_old_location_record_still_reads_for_any_page(tmp_path: Path) -> None:
    store, text, _ = _world(tmp_path)
    with acting_as(ALICE):
        assert ROUTED in store.vault.read_page(text, None, unredacted=True)
        assert ROUTED in store.vault.read_page(text, {"type": "person"}, unredacted=True)


def test_owned_record_is_found_from_the_page_being_read(tmp_path: Path) -> None:
    store, text, record_id = _world(tmp_path)
    _move_to_owner(store, record_id, screen.PageOwner("person", UID))
    with acting_as(ALICE):
        assert ROUTED in store.vault.read_page(text, FM, unredacted=True)
        # the same pointer on a page that does not own the record stays withheld
        other = {"type": "person", "uid": "89abcdef"}
        assert store.vault.read_page(text, other, unredacted=True) == text
        assert store.vault.read_page(text, None, unredacted=True) == text
    with acting_as(BOB):
        assert store.vault.read_page(text, FM, unredacted=True) == text


def test_owned_record_that_is_not_what_the_pointer_named_is_withheld(tmp_path: Path) -> None:
    store, text, record_id = _world(tmp_path)
    owner = screen.PageOwner("person", UID)
    backend = store._locations["vault"].backend
    backend.put(screen.owner_record_key(owner, record_id), b"not a vault record\n")
    with acting_as(ALICE):
        assert store.vault.read_page(text, FM, unredacted=True) == text


def test_records_root_for_read_answers_as_the_write_side_does(tmp_path: Path) -> None:
    cfg = {"storage": {"mapping": {"pii": "excluded"}}}
    root = tmp_path / "knowledge"
    root.mkdir()
    store = unopened_store(root)
    dest = storage.record_destination(store, cfg, page_type="pii")
    assert storage.records_root_for_read(store, cfg, surface_class="pii") == dest.root
    unmapped = storage.records_root_for_read(store, {}, surface_class="pii")
    assert unmapped == storage.record_destination(store, {}, page_type="pii").root
    with pytest.raises(TypeError):
        storage.put_record(unmapped, "x.md", "x")  # type: ignore[arg-type]
