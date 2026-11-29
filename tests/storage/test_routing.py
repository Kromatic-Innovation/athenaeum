# SPDX-License-Identifier: Apache-2.0
"""``routing.resolve`` and the facade's routing questions (athenaeum#3237)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage import routing
from athenaeum.storage.backend import Key
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME, Discard, Ref
from tests.storage.facade_support import _store_locations, as_owner, facade  # noqa: F401

pytestmark = pytest.mark.usefixtures("as_owner")

CONFIG: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {
            "vault": {
                "backend": "memory",
                "surface_root": "vault",
                "sensitive": True,
                "corpus_policy": {},
            },
            "vault2": {
                "backend": "memory",
                "surface_root": "vault2",
                "sensitive": True,
                "corpus_policy": {},
            },
        },
        "mapping": {"secret": "vault"},
        "routes": [
            {"page_type": "person", "fields": ["email"], "to": ["vault", "vault2"]},
            {"page_type": "junk", "to": []},
        ],
    }
}


def test_unrouted_refs_live_in_the_default_location() -> None:
    assert routing.resolve(Ref("raw", "a.md"), config=CONFIG) == [
        (DEFAULT_ADAPTER_NAME, Key("raw", "a.md"))
    ]
    assert routing.resolve(Ref("pages", "a.md", "note"), config=CONFIG) == [
        (DEFAULT_ADAPTER_NAME, Key("pages", "a.md"))
    ]
    assert routing.resolve(Ref("pages", "a.md"), config=None) == [
        (DEFAULT_ADAPTER_NAME, Key("pages", "a.md"))
    ]


def test_a_mapped_page_type_and_a_routed_field_follow_route_for() -> None:
    assert routing.resolve(Ref("pages", "s.md", "secret"), config=CONFIG) == [
        ("vault", Key("pages", "s.md"))
    ]
    assert routing.resolve(Ref("pages", "p.md", "person"), "email", config=CONFIG) == [
        ("vault", Key("pages", "p.md")),
        ("vault2", Key("pages", "p.md")),
    ]
    # a field the rule does not name stays on the page
    assert routing.resolve(Ref("pages", "p.md", "person"), "name", config=CONFIG) == [
        (DEFAULT_ADAPTER_NAME, Key("pages", "p.md"))
    ]


def test_a_discard_rule_answers_with_discard() -> None:
    answer = routing.resolve(Ref("pages", "j.md", "junk"), config=CONFIG)
    assert isinstance(answer, Discard)
    assert answer.rule


def test_a_pinned_location_without_a_page_type_is_used_as_given() -> None:
    assert routing.resolve(Ref("pages", "s.md", None, "vault2"), config=CONFIG) == [
        ("vault2", Key("pages", "s.md"))
    ]
    assert routing.resolve(Ref("raw", "a", None, "vault"), config=CONFIG) == [
        ("vault", Key("raw", "a"))
    ]


def test_a_pinned_location_cannot_override_routing() -> None:
    # vault routing: a "secret" page is stored in vault only
    with pytest.raises(ValueError, match="cannot override routing"):
        routing.resolve(Ref("pages", "s.md", "secret", DEFAULT_ADAPTER_NAME), config=CONFIG)
    # a routed field
    with pytest.raises(ValueError, match="cannot override routing"):
        routing.resolve(
            Ref("pages", "p.md", "person", DEFAULT_ADAPTER_NAME), "email", config=CONFIG
        )
    # the location routing chose is accepted
    assert routing.resolve(Ref("pages", "s.md", "secret", "vault"), config=CONFIG) == [
        ("vault", Key("pages", "s.md"))
    ]
    # a discard rule wins over a pin
    answer = routing.resolve(Ref("pages", "j.md", "junk", DEFAULT_ADAPTER_NAME), config=CONFIG)
    assert isinstance(answer, Discard)
    with pytest.raises(ValueError):
        routing.resolve(Ref("raw", "a", None, "vault"), "email", config=CONFIG)


def test_the_facade_refuses_a_pinned_write_that_would_dodge_the_vault(tmp_path: Path) -> None:
    store = facade(tmp_path, CONFIG)
    with pytest.raises(ValueError, match="cannot override routing"):
        store.pages.put("alice.md", b"SSN", page_type="secret", location=DEFAULT_ADAPTER_NAME)
    assert store.pages.put("j.md", b"x", page_type="junk", location=DEFAULT_ADAPTER_NAME) == {}
    assert list((tmp_path / "knowledge").rglob("alice.md")) == []


def test_a_discarded_write_stores_nothing_and_counts(tmp_path: Path) -> None:
    routing.reset_discard_counts()
    store = facade(tmp_path, CONFIG)
    assert store.pages.put("j.md", b"x", page_type="junk") == {}
    assert sum(routing.discard_counts().values()) == 1
    assert store.pages.list() == []


def test_the_facade_answers_layout_questions(tmp_path: Path) -> None:
    store = facade(tmp_path, CONFIG)
    assert set(store.locations()) >= {DEFAULT_ADAPTER_NAME, "excluded", "vault", "vault2"}
    assert store.location_for("secret") == "vault"
    assert store.location_for("note") == DEFAULT_ADAPTER_NAME
    note, secret = store.policy("note"), store.policy("secret")
    assert (note.embedded, note.recallable, note.merge_eligible, note.sensitive) == (
        True,
        True,
        True,
        False,
    )
    assert (secret.embedded, secret.recallable, secret.merge_eligible, secret.sensitive) == (
        False,
        False,
        False,
        True,
    )
    assert store.capabilities("vault").append
    assert store.capabilities(DEFAULT_ADAPTER_NAME).move


def test_a_multi_target_write_lands_in_every_target(tmp_path: Path) -> None:
    store = facade(tmp_path, CONFIG)
    versions = store.pages.put("p.md", b"x", page_type="person", field="email")
    assert set(versions) == {"vault", "vault2"}
    assert store.pages.read("p.md", location="vault2") == b"x"


def test_each_location_registers_its_root_with_the_local_face(tmp_path: Path) -> None:
    from athenaeum.storage import local

    facade(tmp_path, CONFIG)
    registered = {str(p) for p in local.store_locations()}
    assert str(tmp_path / "knowledge") in {str(Path(p)) for p in registered} or any(
        r.endswith("knowledge") for r in registered
    )
    assert any(r.endswith("excluded") for r in registered)


def test_the_backend_key_reaches_adapters_and_the_legacy_store_refuses_memory(
    tmp_path: Path,
) -> None:
    adapters = routing.available_adapters(CONFIG)
    assert adapters["vault"].backend == "memory"
    with pytest.raises(routing.StorageConfigError, match="memory"):
        routing.open_store(CONFIG, tmp_path)
    bad = {"storage": {"adapters": {"x": {"backend": "tape", "surface_root": "x"}}}}
    with pytest.raises(routing.StorageConfigError, match="backend"):
        routing.available_adapters(bad)


def test_legacy_names_still_work_through_the_facade(tmp_path: Path) -> None:
    store = facade(tmp_path)
    assert store.legacy is store.legacy
    assert store.legacy.read_only_surfaces() == frozenset()
