# SPDX-License-Identifier: Apache-2.0
"""Identifier look-ups follow the contact-details right (athenaeum#4229).

A caller without read on the location holding contact records gets the same answer
whether or not an address is known, and a read of one entity says only that contact
details are withheld. The owner's own command line, hooks and the librarian are
unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, identity_resolution, pii
from athenaeum.request_context import acting_as
from tests.test_access_scan_rows import (
    EXCLUDED,
    FEW,
    _call,
    _fresh_locations,
    _local_call,
    _people,
    _person_config,
    _rows_of,
    _server,
    _store,
    issuer,
)
from tests.test_mcp_oauth_resource_server import ALLOWED_SUBJECT, ISSUER, _FakeIssuer
from tests.test_mcp_oauth_resource_server import (
    _no_ambient_serve_auth_env as _env_fixture,
)

_no_ambient_serve_auth_env = _env_fixture
__all__ = ["_fresh_locations", "issuer"]

KNOWN, SECOND, UNKNOWN = "p1@example.org", "second.one@example.org", "nobody@example.org"


def _knowledge(tmp_path: Path) -> Path:
    """Three people; the second has two addresses, one known only to the record."""
    knowledge = _people(tmp_path, FEW)
    record = pii.contacts_surface_root(knowledge, _person_config()) / "p001-contact.md"
    record.write_text(
        "---\nuid: p001\npii: true\nemails:\n  - p1@example.org\n"
        "  - Second.One@Example.org\n---\n",
        encoding="utf-8",
    )
    return knowledge


def grant_contacts(monkeypatch: pytest.MonkeyPatch, knowledge: Path) -> None:
    """Give the remote identity read on the contact records, before a server starts."""
    from tests import test_access_scan_rows as rows

    config = _person_config()
    config["access"]["grants"].append(
        {"to": "person:me-remote", "role": "remote", "on": [EXCLUDED]}
    )
    monkeypatch.setattr(rows, "_person_config", lambda: config)
    # A served process also asks the location's own declaration (athenaeum#3176).
    declared = pii.contacts_surface_root(knowledge, _person_config()) / "_store"
    declared.mkdir()
    reader = {"iss": ISSUER, "sub": ALLOWED_SUBJECT}
    (declared / "access.yaml").write_text(
        json.dumps(
            {
                "version": 1,
                "store_id": "st_q7m2xk4vwz5d",
                "roles": {"reader": {"rights": ["read"], "members": [reader]}},
            }
        ),
        encoding="utf-8",
    )


def _recall(app: Any, issuer: _FakeIssuer, query: str, **args: Any) -> str:
    error, text = _call(app, issuer, "recall", query=query, **args)
    assert error is False, text
    return text


@pytest.mark.parametrize("sensitive", [False, True])
@pytest.mark.parametrize(
    "query", [KNOWN, KNOWN.upper(), SECOND, "who is " + KNOWN + "?"]
)
def test_a_known_address_is_answered_as_an_unknown_one(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    query: str,
    sensitive: bool,
) -> None:
    app = _server(tmp_path, _knowledge(tmp_path), issuer)
    args: dict[str, Any] = {"include_sensitive": sensitive}

    known = _recall(app, issuer, query, **args)
    unknown = _recall(app, issuer, UNKNOWN, **args)
    asked = identity_resolution._detect_email_handle(query)
    assert asked is not None

    assert known.replace(pii.normalize_identifier(asked), UNKNOWN) == unknown
    assert "p001" not in known and "Person 1" not in known


def test_both_answers_cost_the_same_work(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _server(tmp_path, _knowledge(tmp_path), issuer)
    _recall(app, issuer, "warm@example.org")

    def opened(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a contact record was opened")

    monkeypatch.setattr(pii, "read_bounce_record", opened)
    monkeypatch.setattr(identity_resolution, "prepare_excluded_index", opened)
    rows = [
        _rows_of(tmp_path, lambda: _recall(app, issuer, query))[:2]
        for query in (KNOWN, UNKNOWN)
    ]

    shapes = [
        [(row.get("resource"), row.get("location"), row.get("outcome")) for row in part]
        for pair in rows
        for part in pair
    ]
    assert shapes[0:2] == shapes[2:4]


def test_an_address_a_readable_page_carries_is_found_as_before(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    from athenaeum import registry
    from athenaeum.storage import local

    knowledge = _knowledge(tmp_path)
    page = knowledge / "wiki" / "p002.md"
    page.write_text(
        page.read_text(encoding="utf-8") + "\nWrite to public@example.org.\n",
        encoding="utf-8",
    )
    store = _store(tmp_path, _person_config())
    with acting_as(access.context.cli()):
        registry.body_email_index_state(knowledge / "wiki").put(
            registry.build_body_email_index(store), expect=local.ANY
        )
    app = _server(tmp_path, knowledge, issuer)

    found = json.loads(_recall(app, issuer, "public@example.org"))

    assert (found["resolved"], found["uid"]) == (True, "p002")
    assert (found["contact_values"], found["redactions"]) == ([], [])


@pytest.mark.parametrize("sensitive", [False, True])
def test_an_entity_read_says_only_that_contact_details_are_withheld(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    sensitive: bool,
) -> None:
    knowledge = _knowledge(tmp_path)
    (pii.contacts_surface_root(knowledge, _person_config()) / "p002-contact.md").unlink()
    app = _server(tmp_path, knowledge, issuer)

    def facts(uid: str) -> dict[str, Any]:
        error, text = _call(
            app,
            issuer,
            "read_entity",
            uid=uid,
            entity_class="person",
            include_sensitive=sensitive,
        )
        assert error is False, text
        read = json.loads(text)
        for page_only in ("uid", "page_path", "frontmatter", "body", "footnotes"):
            read.pop(page_only)
        return read

    with_record, without = facts("p001"), facts("p002")

    assert with_record == without
    assert with_record["contact_details_withheld"] is True
    assert with_record["contact_record_path"] is None
    assert with_record["redactions"] == []
    assert with_record["do_not_email"]["marked"] is False


def _marked(knowledge: Path) -> None:
    record = pii.contacts_surface_root(knowledge, _person_config()) / "p001-contact.md"
    record.write_text(
        "---\nuid: p001\npii: true\nemails:\n  - p1@example.org\n"
        'do_not_email: "asked at p1@example.org"\n---\n',
        encoding="utf-8",
    )


def _copy_marks(tmp_path: Path, knowledge: Path) -> None:
    from athenaeum import librarian
    from tests.test_librarian_run_phases import _make_ctx

    config = _person_config()
    _store(tmp_path, config)
    ctx = _make_ctx(tmp_path, knowledge_root=knowledge)
    ctx.config = config
    with acting_as(access.context.cli()):
        librarian._run_do_not_email_copy_phase(ctx)


@pytest.mark.parametrize("rights", [None, ["read"]], ids=["may-file", "read-only"])
def test_a_record_mark_is_shown_from_the_page_and_no_record_is_opened(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    rights: list[str] | None,
) -> None:
    from tests import test_access_scan_rows as rows

    if rights is not None:
        config = _person_config()
        config["access"]["roles"]["remote"] = rights
        monkeypatch.setattr(rows, "_person_config", lambda: config)
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    _copy_marks(tmp_path, knowledge)
    app = _server(tmp_path, knowledge, issuer)

    def opened(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a contact record was opened")

    monkeypatch.setattr(pii, "read_bounce_record", opened)

    error, text = _call(app, issuer, "read_entity", uid="p001", entity_class="person")

    assert error is False, text
    state = json.loads(text)["do_not_email"]
    assert state["marked"] is True
    assert (state["reason"], state["observed_at"]) == (None, None)
    assert KNOWN not in text


def test_the_copy_of_a_mark_is_a_page_change_made_once(tmp_path: Path) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    pages = sorted((knowledge / "wiki").glob("p*.md"))
    record = pii.contacts_surface_root(knowledge, _person_config()) / "p001-contact.md"
    kept = record.read_bytes()

    _copy_marks(tmp_path, knowledge)
    once = [page.read_text(encoding="utf-8") for page in pages]
    _copy_marks(tmp_path, knowledge)

    assert [page.read_text(encoding="utf-8") for page in pages] == once
    assert ["do_not_email: true" in text for text in once] == [False, True, False]
    assert "asked at" not in once[1] and "do_not_email_" not in once[1]
    assert record.read_bytes() == kept  # the send guards read it as before


def test_the_engine_still_reads_a_mark_from_the_record(tmp_path: Path) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    store = _store(tmp_path, _person_config())

    with acting_as(access.context.cli()):
        found = identity_resolution.resolve_handle_query(
            store, store, KNOWN, config=_person_config(), with_pii=True
        )

    assert found is not None
    assert [v.do_not_email.marked for v in found.contact_values] != []
    assert all(v.do_not_email.marked for v in found.contact_values)


def test_a_caller_who_may_read_the_records_resolves_as_before(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    knowledge = _knowledge(tmp_path)
    grant_contacts(monkeypatch, knowledge)
    app = _server(tmp_path, knowledge, issuer)

    found = json.loads(_recall(app, issuer, SECOND))
    _, text = _call(app, issuer, "read_entity", uid="p001", entity_class="person")

    assert (found["resolved"], found["uid"]) == (True, "p001")
    assert [m["value_count"] for m in found["redactions"]] == [2]
    assert "contact_details_withheld" not in json.loads(text)


@pytest.mark.parametrize("caller", ["cli", "hook", "scheduled", "librarian"])
def test_the_engines_own_callers_resolve_as_before(tmp_path: Path, caller: str) -> None:
    from athenaeum.request_context import RequestContext

    _knowledge(tmp_path)
    store = _store(tmp_path, _person_config())
    who = (
        RequestContext.system("librarian")
        if caller == "librarian"
        else getattr(access.context, caller)()
    )

    with acting_as(who):
        found = identity_resolution.resolve_handle_query(
            store, store, SECOND, config=_person_config(), cache_dir=tmp_path / "cache"
        )

    assert found is not None
    assert (found.resolved, found.uid) == (True, "p001")


def test_a_local_server_answers_its_owner_as_before(
    tmp_path: Path, _no_ambient_serve_auth_env: Any
) -> None:
    server = _server(tmp_path, _knowledge(tmp_path), None)

    error, text = _local_call(server, "recall", query=KNOWN)
    _, read = _local_call(server, "read_entity", uid="p001", entity_class="person")

    assert error is False, text
    assert json.loads(text)["uid"] == "p001"
    assert "contact_details_withheld" not in json.loads(read)


@pytest.mark.parametrize("field", ["emails", "alt_emails"])
def test_a_listing_predicate_on_an_address_tells_nothing(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any, field: str
) -> None:
    app = _server(tmp_path, _knowledge(tmp_path), issuer)

    def listed(value: str) -> str:
        predicate = {"fields": field, "kind": "substring", "value": value}
        error, text = _call(
            app, issuer, "enumerate_entities", entity_type="person", predicates=[predicate]
        )
        assert error is False, text
        return text

    assert listed(KNOWN) == listed(UNKNOWN)


def test_remembering_an_address_answers_alike(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    import re

    app = _server(tmp_path, _knowledge(tmp_path), issuer)

    def remembered(value: str) -> tuple[bool, str]:
        error, text = _call(app, issuer, "remember", content=f"Spoke with {value}.")
        return error, re.sub(r"[0-9a-fTZ-]{6,}(\.md)?", "#", text)

    assert remembered(KNOWN) == remembered(UNKNOWN)


@pytest.mark.parametrize("rights", [None, ["read"]], ids=["may-file", "read-only"])
def test_a_read_without_the_right_costs_the_same_with_and_without_a_record(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    rights: list[str] | None,
) -> None:
    from tests import test_access_scan_rows as rows

    if rights is not None:
        config = _person_config()
        config["access"]["roles"]["remote"] = rights
        monkeypatch.setattr(rows, "_person_config", lambda: config)
    knowledge = _knowledge(tmp_path)
    (pii.contacts_surface_root(knowledge, _person_config()) / "p002-contact.md").unlink()
    _marked(knowledge)
    app = _server(tmp_path, knowledge, issuer)
    args = {"entity_class": "person"}
    _call(app, issuer, "read_entity", uid="p000", **args)  # the indexes are built once

    def cost(uid: str) -> list[Any]:
        decisions, audit, _ = _rows_of(
            tmp_path, lambda: _call(app, issuer, "read_entity", uid=uid, **args)
        )
        return [
            [(r.get("resource"), r.get("location"), r.get("outcome")) for r in part]
            for part in (decisions, audit)
        ]

    assert cost("p001") == cost("p002")
