# SPDX-License-Identifier: Apache-2.0
"""A scan of a surface is one decision per location, not one per record.

Serving one entity, or a listing of a type, looks through every record to find the
ones it returns. Each record looked at used to be checked and recorded on its own, so
the ledgers grew by several rows per record in the store for one read. The pages and
records actually returned are still checked and recorded one by one.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, pii, storage
from athenaeum.request_context import acting_as
from athenaeum.storage import dir_view, ledger_bounds, local, scan_checks
from athenaeum.storage.authz import AccessDenied
from tests.test_access_own_reads_policy_4171 import (
    EXCLUDED,
    _audit,
    _call,
    _config,
    _counted,
    _decisions,
    _knowledge,
    _store,
)
from tests.test_mcp_oauth_resource_server import ALLOWED_SUBJECT, _FakeIssuer
from tests.test_mcp_oauth_resource_server import ISSUER as _ISSUER
from tests.test_mcp_oauth_resource_server import (
    _no_ambient_serve_auth_env as _env_fixture,
)
from tests.test_mcp_oauth_resource_server import (
    issuer as _issuer_fixture,
)

_no_ambient_serve_auth_env = _env_fixture
issuer = _issuer_fixture

FEW, MANY = 3, 30


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    local._reset_store_locations()
    yield
    ledger_bounds._reset()
    local._reset_store_locations()


def _person_config() -> dict[str, Any]:
    """The published single-owner recipe, with a person's contact fields kept off the page."""
    config = _config()
    config["storage"]["mapping"] = {"pii": EXCLUDED}
    config["storage"]["routes"] = [
        {"page_type": "person", "fields": ["emails"], "to": [EXCLUDED]}
    ]
    config["search_backend"] = "keyword"
    return config


def _people(tmp_path: Path, count: int) -> Path:
    knowledge = _knowledge(tmp_path)
    records = pii.contacts_surface_root(knowledge, _person_config())
    records.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (knowledge / "wiki" / f"p{i:03d}.md").write_text(
            f"---\nuid: p{i:03d}\nname: Person {i}\ntype: person\n---\n\nNotes.\n",
            encoding="utf-8",
        )
        (records / f"p{i:03d}-contact.md").write_text(
            f"---\nuid: p{i:03d}\npii: true\nemails:\n  - p{i}@example.org\n---\n",
            encoding="utf-8",
        )
    return knowledge


def _server(
    tmp_path: Path,
    knowledge: Path,
    issuer: _FakeIssuer | None,
) -> Any:
    from athenaeum.mcp_server import create_server
    from tests.test_mcp_oauth_resource_server import _serve_auth

    remote: dict[str, Any] = {}
    if issuer is not None:
        remote = {
            "transport": "http",
            "serve_auth": _serve_auth(allowed_identities=frozenset({ALLOWED_SUBJECT})),
            "jwks_http_client": issuer.http_client(),
        }
    with acting_as(access.context.serve()), access.authorizing():
        server = create_server(
            store=knowledge / "raw",
            wiki_store=knowledge / "wiki",
            cache_dir=tmp_path / "cache",
            config=_person_config(),
            **remote,
        )
    return server if issuer is None else server.http_app(path="/mcp")


def _local_call(server: Any, tool: str, **args: Any) -> tuple[bool, str]:
    from fastmcp import Client

    async def go() -> tuple[bool, str]:
        async with Client(server) as client:
            result = await client.call_tool(tool, args, raise_on_error=False)
            return result.is_error, "".join(getattr(c, "text", "") for c in result.content)

    with acting_as(access.context.serve()):
        return asyncio.run(go())


def _rows_of(tmp_path: Path, run: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Any]:
    ledger_bounds.flush()
    decisions, audit = len(_decisions(tmp_path)), len(_audit(tmp_path))
    result = run()
    ledger_bounds.flush()
    return _decisions(tmp_path)[decisions:], _audit(tmp_path)[audit:], result


def _remote(tmp_path: Path, issuer: _FakeIssuer, count: int, tool: str, **args: Any) -> Any:
    base = tmp_path / str(count)
    app = _server(base, _people(base, count), issuer)
    return _rows_of(base, lambda: _call(app, issuer, tool, **args))


def test_a_remote_read_of_one_person_does_not_grow_with_the_store(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    args = {"uid": "p001", "entity_class": "person"}
    few, few_audit, (error, text) = _remote(tmp_path, issuer, FEW, "read_entity", **args)
    many, many_audit, (many_error, _) = _remote(tmp_path, issuer, MANY, "read_entity", **args)

    assert (error, many_error) == (False, False), text
    assert (len(many), len(many_audit)) == (len(few), len(few_audit))
    # the listing, the scan that found the record, and the record that was read
    assert [r["resource"] for r in many].count(f"loc:{EXCLUDED}") == 3
    assert [r["location"] for r in many_audit].count(EXCLUDED) == 3


def test_a_remote_listing_of_people_does_not_grow_with_the_store(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    args = {"entity_type": "person", "limit": 2}
    few, few_audit, (error, text) = _remote(tmp_path, issuer, FEW, "enumerate_entities", **args)
    many, many_audit, (_, many_text) = _remote(
        tmp_path, issuer, MANY, "enumerate_entities", **args
    )

    assert error is False, text
    assert len(json.loads(many_text)["hits"]) == 2
    assert (len(many), len(many_audit)) == (len(few), len(few_audit))


def test_each_page_a_listing_returns_has_its_own_row(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    app = _server(tmp_path, _people(tmp_path, MANY), issuer)
    args: dict[str, Any] = {"entity_type": "person"}
    _call(app, issuer, "enumerate_entities", limit=1, **args)  # the classes are read once
    one, _, _ = _rows_of(
        tmp_path, lambda: _call(app, issuer, "enumerate_entities", limit=1, **args)
    )
    five, _, _ = _rows_of(
        tmp_path, lambda: _call(app, issuer, "enumerate_entities", limit=5, **args)
    )

    assert len(five) - len(one) == 4


def test_each_sensitive_record_a_recall_returns_has_its_own_row(tmp_path: Path) -> None:
    from athenaeum.mcp_server import recall_search

    config = _person_config()
    _people(tmp_path, MANY)
    store = _store(tmp_path, config)

    def recall(top_k: int) -> list[dict[str, Any]]:
        with acting_as(access.context.cli(request_id=f"r{top_k}")):
            _, audit, text = _rows_of(
                tmp_path,
                lambda: recall_search(
                    store,
                    "Person Notes",
                    top_k,
                    search_backend="keyword",
                    config=config,
                    with_pii=True,
                ),
            )
        assert text.count("**emails:**") == top_k, text
        return [r for r in audit if r["location"] == EXCLUDED]

    one, five = recall(1), recall(5)

    assert len(five) - len(one) == 4


def test_a_refused_local_sensitive_read_is_recorded_and_does_not_grow_with_the_store(
    tmp_path: Path, _no_ambient_serve_auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read(count: int) -> Any:
        base = tmp_path / str(count)
        knowledge = _people(base, count)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(base / "cache"))
        # As `athenaeum serve` does, a second store is open on the root, without
        # the policy's authorizer: it refuses a local agent the excluded location.
        other = storage.facade_for(knowledge, {"storage": _person_config()["storage"]})
        server = _server(base, knowledge, None)
        assert other is not None
        return _rows_of(
            base,
            lambda: _local_call(
                server, "read_entity", uid="p001", entity_class="person", include_sensitive=True
            ),
        )

    few, few_audit, (error, text) = read(FEW)
    many, many_audit, (many_error, _) = read(MANY)

    assert (error, many_error) == (True, True), text
    assert "read refused on location 'excluded'" in text
    assert "p1@example.org" not in text
    assert [r["outcome"] for r in many_audit if r["location"] == EXCLUDED].count("denied") == 1
    assert (len(many), len(many_audit)) == (len(few), len(few_audit))


def test_an_unchanged_surface_still_refuses_a_caller_who_may_not_list_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.contact_index_cache import load_with_stats

    records = pii.contacts_surface_root(_people(tmp_path, FEW), _person_config())
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    load_with_stats(records, cache)
    # As `athenaeum serve` does, a second store is open on the root, without the
    # policy's authorizer: it refuses a local agent the excluded location.
    other = storage.facade_for(tmp_path / "knowledge", {"storage": _person_config()["storage"]})
    assert other is not None

    with acting_as(access.context.serve()), pytest.raises(AccessDenied):
        load_with_stats(records, cache)


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("recall", {"query": "Person Notes"}),
        ("enumerate_entities", {"entity_type": "person"}),
        ("read_entity", {"uid": "p001", "entity_class": "person"}),
        ("entity_schema", {}),
    ],
)
def test_a_log_that_fails_part_way_through_a_read_is_never_a_shorter_answer(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    args: dict[str, Any],
) -> None:
    from athenaeum import search
    from athenaeum.access import audit
    from athenaeum.entity_schema import clear_entity_class_cache

    config = {**_person_config(), "search_backend": "fts5"}
    monkeypatch.setattr(f"{__name__}._person_config", lambda: config)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    knowledge = _people(tmp_path, FEW)
    with acting_as(access.context.cli(request_id="index")):
        search.build_fts5_index(_store(tmp_path, config), tmp_path / "cache")
    app = _server(tmp_path, knowledge, issuer)

    real = audit.append_decision
    left = [1000]

    def failing_later(**fields: Any) -> Any:
        if left[0] <= 0:
            raise audit.AuditUnwritable("cannot write the decision log")
        left[0] -= 1
        return real(**fields)

    monkeypatch.setattr(audit, "append_decision", failing_later)

    def call(rows: int) -> tuple[bool, str]:
        clear_entity_class_cache()
        left[0] = rows
        return _call(app, issuer, tool, **args)

    call(1000)  # the server's own first reads
    whole = call(1000)
    appended = 1000 - left[0]
    assert whole[0] is False, whole[1]

    for rows in range(appended):
        error, text = call(rows)
        if error:
            assert "not-permitted" in text
        else:
            assert text == whole[1], f"after {rows} rows"
        left[0] = 1000
        after = _call(app, issuer, tool, **args)  # nothing short was kept for later
        assert after == whole, f"the call following one that failed after {rows} rows"
    assert call(1000) == whole


# -- the scan's memory of a decision ----------------------------------------------------


def _records(tmp_path: Path) -> Path:
    records = tmp_path / "knowledge" / EXCLUDED
    records.mkdir(parents=True, exist_ok=True)
    for name in ("a.md", "b.md", "c.md"):
        (records / name).write_text("---\nuid: x\n---\n", encoding="utf-8")
    return records


def _scan(records: Path, names: tuple[str, ...]) -> None:
    once: dict[Any, Any] = {}
    for name in names:
        with scan_checks(once):
            dir_view(records).pages.read(name)


def test_the_owners_own_scan_is_still_counted_read_by_read(tmp_path: Path) -> None:
    store = _store(tmp_path, _config())
    records = _records(tmp_path)
    with acting_as(access.context.cli()):
        _scan(records, ("a.md", "b.md", "c.md"))
    ledger_bounds.flush()

    assert store is not None
    assert [r["count"] for r in _counted(_audit(tmp_path))] == [3]


def test_a_scan_is_one_row_for_a_caller_whose_reads_are_rows(tmp_path: Path) -> None:
    store = _store(tmp_path, _config())
    records = _records(tmp_path)
    with acting_as(access.context.cli(request_id="r1")):
        _scan(records, ("a.md", "b.md", "c.md"))

    assert store is not None
    assert [r["outcome"] for r in _audit(tmp_path)] == ["granted"]


def test_a_scan_that_changes_caller_is_checked_again(tmp_path: Path) -> None:
    store = _store(tmp_path, _config())
    records = _records(tmp_path)
    once: dict[Any, Any] = {}
    with acting_as(access.context.cli(request_id="r1")):
        with scan_checks(once):
            dir_view(records).pages.read("a.md")
    with acting_as(access.context.serve()):
        with pytest.raises(AccessDenied):
            with scan_checks(once):
                dir_view(records).pages.read("b.md")

    assert store is not None
    assert [r["outcome"] for r in _audit(tmp_path)] == ["granted", "denied"]


def test_a_refusal_is_not_remembered(tmp_path: Path) -> None:
    store = _store(tmp_path, _config())
    records = _records(tmp_path)
    once: dict[Any, Any] = {}
    with acting_as(access.context.serve()):
        for name in ("a.md", "b.md"):
            with pytest.raises(AccessDenied):
                with scan_checks(once):
                    dir_view(records).pages.read(name)

    assert store is not None
    assert [r["outcome"] for r in _audit(tmp_path)] == ["denied", "denied"]


def test_a_check_for_one_operation_does_not_answer_for_another(tmp_path: Path) -> None:
    config = _config()
    config["access"]["roles"]["remote"] = ["read"]
    config["access"]["grants"].append(
        {"to": "person:me-remote", "role": "remote", "on": [EXCLUDED]}
    )
    store = _store(tmp_path, config)
    records = _records(tmp_path)
    remote = access.context.http((_ISSUER, ALLOWED_SUBJECT), "client", request_id="r1")
    once: dict[Any, Any] = {}
    with acting_as(remote):
        with scan_checks(once):
            dir_view(records).pages.read("a.md")
        with scan_checks(once), pytest.raises(AccessDenied):
            dir_view(records).pages.put("a.md", b"changed")

    assert store is not None
    assert [r["outcome"] for r in _audit(tmp_path)] == ["granted", "denied"]
    assert (records / "a.md").read_bytes() != b"changed"


def test_a_record_with_no_uid_value_is_not_indexed_as_the_word_none(tmp_path: Path) -> None:
    records = tmp_path / "records"
    records.mkdir()
    (records / "a.md").write_text("---\nuid:\nemails:\n  - a@example.org\n---\n", encoding="utf-8")

    assert pii.ExcludedRecordIndex(records).by_uid("None") is None
    assert pii.resolve_contact_record_for_uid(records, "None") is None

