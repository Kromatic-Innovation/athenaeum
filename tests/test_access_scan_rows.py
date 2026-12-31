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
from tests.store_support import callers_store, unopened_store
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
_READ_PAGE = {"uid": "p001", "entity_class": "person"}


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
    records = pii.contacts_surface_root(unopened_store(knowledge), _person_config())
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
    backend: str = "keyword",
    audit_log_path: Path | None = None,
) -> Any:
    from athenaeum.mcp_server import create_server
    from tests.test_mcp_oauth_resource_server import _serve_auth

    remote: dict[str, Any] = {}
    if issuer is not None:
        remote = {
            "transport": "http",
            "serve_auth": _serve_auth(allowed_identities=frozenset({ALLOWED_SUBJECT})),
            "jwks_http_client": issuer.http_client(),
            "audit_log_path": audit_log_path,
        }
    with acting_as(access.context.serve()), access.authorizing():
        server = create_server(
            callers_store(knowledge, _person_config()),
            cache_dir=tmp_path / "cache",
            config=_person_config(),
            search_backend=backend,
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


def _permitted_server(
    base: Path, count: int, issuer: _FakeIssuer, monkeypatch: pytest.MonkeyPatch
) -> Any:
    """A server whose remote identity may read the contact records."""
    from tests.test_access_identifier_lookups import grant_contacts

    knowledge = _people(base, count)
    grant_contacts(monkeypatch, knowledge)
    return _server(base, knowledge, issuer)


def test_a_remote_read_of_one_person_does_not_grow_with_the_store(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def read(count: int) -> Any:
        base = tmp_path / str(count)
        with monkeypatch.context() as patch:
            app = _permitted_server(base, count, issuer, patch)
            args = {"uid": "p001", "entity_class": "person"}
            return _rows_of(base, lambda: _call(app, issuer, "read_entity", **args))

    few, few_audit, (error, text) = read(FEW)
    many, many_audit, (many_error, _) = read(MANY)

    assert (error, many_error) == (False, False), text
    assert (len(many), len(many_audit)) == (len(few), len(few_audit))
    # whether the caller may read the records, the listing, the look-up of the record,
    # the check of its uid, and the read of it
    assert [r["resource"] for r in many].count(f"loc:{EXCLUDED}") == 5
    assert [r["location"] for r in many_audit].count(EXCLUDED) == 5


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
    from athenaeum.recall_service import recall_search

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

    records = pii.contacts_surface_root(unopened_store(_people(tmp_path, FEW)), _person_config())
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



# -- what a request can make the store walk (athenaeum#4229) ----------------------------


def _key_file(base: Path) -> Path:
    return base / "cache" / "_erasure_hmac_key"


@pytest.mark.parametrize("broken", ["corrupt", "directory"])
def test_an_unusable_erasure_key_does_not_change_what_a_read_answers(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any, broken: str
) -> None:
    def read(count: int) -> Any:
        base = tmp_path / str(count)
        app = _server(base, _people(base, count), issuer)
        (base / "cache").mkdir(exist_ok=True)
        if broken == "corrupt":
            _key_file(base).write_text("not a key", encoding="utf-8")
        else:
            _key_file(base).mkdir()
        return _rows_of(
            base, lambda: _call(app, issuer, "read_entity", uid="p001", entity_class="person")
        )

    few, _, (error, text) = read(FEW)
    many, _, (many_error, _) = read(MANY)

    assert (error, many_error) == (False, False), text
    assert "Person 1" in text
    assert len(many) == len(few)


def test_an_unknown_uid_does_not_grow_with_the_store(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    args = {"uid": "nobody", "entity_class": "person"}
    few, few_audit, (_, text) = _remote(tmp_path, issuer, FEW, "read_entity", **args)
    many, many_audit, _ = _remote(tmp_path, issuer, MANY, "read_entity", **args)

    assert "not found" in text
    assert (len(many), len(many_audit)) == (len(few), len(few_audit))


def test_the_first_read_of_a_page_named_without_its_uid_does_not_grow_with_the_store(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    def read(count: int) -> Any:
        base = tmp_path / str(count)
        knowledge = _people(base, count)
        (knowledge / "wiki" / "p001.md").rename(knowledge / "wiki" / "one.md")
        app = _server(base, knowledge, issuer)
        return _rows_of(
            base, lambda: _call(app, issuer, "read_entity", uid="p001", entity_class="person")
        )

    few, few_audit, (error, text) = read(FEW)
    many, many_audit, _ = read(MANY)

    assert error is False, text
    assert "Person 1" in text
    assert (len(many), len(many_audit)) == (len(few), len(few_audit))


@pytest.mark.parametrize("backend", ["keyword", "fts5"])
def test_a_recall_records_what_it_returns_not_what_it_looked_at(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    from athenaeum import search

    def recalls(count: int) -> list[Any]:
        base = tmp_path / str(count)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(base / "cache"))
        knowledge = _people(base, count)
        for i in range(count):  # every page links to another, so a hit has a link
            page = knowledge / "wiki" / f"p{i:03d}.md"
            link = f"\nSee [[p{(i + 1) % count:03d}]].\n"
            page.write_text(page.read_text(encoding="utf-8") + link, encoding="utf-8")
        if backend == "fts5":
            with acting_as(access.context.cli(request_id="index")):
                search.build_fts5_index(_store(base, _person_config()), base / "cache")
        app = _server(base, knowledge, issuer, backend)
        _call(app, issuer, "recall", query="Person", top_k=1)  # the classes are read once
        return [
            _rows_of(base, lambda: _call(app, issuer, "recall", query="Person", top_k=k))
            for k in (1, 5)
        ]

    measured = {}
    for count in (10, MANY):
        (one, one_audit, (error, one_text)), (five, five_audit, (_, five_text)) = recalls(count)
        assert error is False, one_text
        assert (one_text.count("**Links:**"), five_text.count("**Links:**")) == (1, 5), five_text
        measured[count] = (len(one), len(five), len(one_audit), len(five_audit))
        # each extra hit returned has rows of its own
        assert len(five) - len(one) >= 4, measured

    assert measured[10] == measured[MANY]


@pytest.mark.parametrize("face", ["view", "keyed"])
def test_a_scan_answered_for_one_location_is_not_answered_for_another(
    tmp_path: Path, face: str
) -> None:
    config = _config()
    config["access"]["roles"]["remote"] = ["read"]
    config["access"]["grants"].append({"to": "person:me-remote", "role": "remote", "on": ["main"]})
    store = _store(tmp_path, config)
    records = _records(tmp_path)
    page = tmp_path / "knowledge" / "wiki" / "a.md"
    page.write_text("---\nuid: a\n---\n", encoding="utf-8")
    remote = access.context.http((_ISSUER, ALLOWED_SUBJECT), "client", request_id="r1")

    def read(path: Path) -> None:
        if face == "view":
            dir_view(path.parent).pages.read(path.name)
        else:
            store.content_reader().read(path)

    once: dict[Any, Any] = {}
    with acting_as(remote), scan_checks(once):
        read(page)
        with pytest.raises(AccessDenied):
            read(records / "a.md")


@pytest.mark.parametrize("face", ["view", "keyed"])
def test_a_scan_answered_by_one_store_is_not_answered_for_another(
    tmp_path: Path, face: str
) -> None:
    allowed = _config()
    allowed["access"]["roles"]["remote"] = ["read"]
    allowed["access"]["grants"].append(
        {"to": "person:me-remote", "role": "remote", "on": [EXCLUDED]}
    )
    stores = {}
    for name, config in (("allowed", allowed), ("refused", _config())):
        base = tmp_path / name
        stores[name] = (_store(base, config), _records(base) / "a.md")
    remote = access.context.http((_ISSUER, ALLOWED_SUBJECT), "client", request_id="r1")

    def read(name: str) -> None:
        store, path = stores[name]
        if face == "view":
            dir_view(path.parent).pages.read(path.name)
        else:
            store.content_reader().read(path)

    once: dict[Any, Any] = {}
    with acting_as(remote), scan_checks(once):
        read("allowed")
        with pytest.raises(AccessDenied):
            read("refused")


def test_a_read_of_one_entity_uses_the_persisted_index(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _permitted_server(tmp_path, MANY, issuer, monkeypatch)
    args = {"uid": "p001", "entity_class": "person"}
    _call(app, issuer, "read_entity", **args)
    parsed: list[Path] = []
    real = pii.read_bounce_record
    monkeypatch.setattr(pii, "read_bounce_record", lambda p: parsed.append(p) or real(p))

    error, text = _call(app, issuer, "read_entity", **args)

    assert error is False, text
    assert {p.name for p in parsed} == {"p001-contact.md"}


def test_a_cache_that_names_another_persons_record_is_not_believed(
    tmp_path: Path, _no_ambient_serve_auth_env: Any
) -> None:
    server = _server(tmp_path, _people(tmp_path, FEW), None)
    args = {"uid": "p001", "entity_class": "person", "include_sensitive": True}
    _local_call(server, "read_entity", **args)
    (cache,) = [
        p for p in (tmp_path / "cache").rglob("*.json") if "p001-contact" in p.read_text("utf-8")
        and "identifier" not in p.name and "key_fingerprint" in p.read_text("utf-8")
    ]
    stored = json.loads(cache.read_text(encoding="utf-8"))
    one, two = (stored["records"][f"p{i:03d}-contact.md"] for i in (1, 2))
    one[1], two[1] = two[1], one[1]
    cache.write_text(json.dumps(stored), encoding="utf-8")

    error, text = _local_call(server, "read_entity", **args)

    assert error is False, text
    assert "p1@example.org" in text
    assert "p2@example.org" not in text


def test_a_read_creates_no_erasure_key(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    app = _server(tmp_path, _people(tmp_path, FEW), issuer)

    error, text = _call(app, issuer, "read_entity", uid="p001", entity_class="person")

    assert error is False, text
    assert "Person 1" in text
    assert not _key_file(tmp_path).exists()


def test_a_read_of_unchanged_records_loads_no_erasure_key(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from athenaeum import erasure

    app = _permitted_server(tmp_path, FEW, issuer, monkeypatch)
    erasure.load_or_create_erasure_key(tmp_path / "cache")
    loads: list[str] = []
    real = erasure.LocalFileKeySource.load
    monkeypatch.setattr(
        erasure.LocalFileKeySource, "load", lambda self: loads.append("load") or real(self)
    )
    args = {"uid": "p001", "entity_class": "person"}

    _call(app, issuer, "read_entity", **args)
    first = len(loads)
    _call(app, issuer, "read_entity", **args)

    assert (first, len(loads)) == (1, 1)


# -- what the memo must never stand in for (athenaeum#4229) -----------------------------


def _remote_reader(subject: str) -> Any:
    return access.context.http((_ISSUER, subject), "client", request_id="r1")


def _excluded_store(tmp_path: Path) -> tuple[Any, Path]:
    config = _config()
    config["access"]["roles"]["remote"] = ["read"]
    config["access"]["grants"].append(
        {"to": "person:me-remote", "role": "remote", "on": [EXCLUDED]}
    )
    return _store(tmp_path, config), _records(tmp_path)


@pytest.mark.parametrize("face", ["view", "keyed"])
def test_a_check_for_one_caller_does_not_answer_for_another_of_the_same_request(
    tmp_path: Path, face: str
) -> None:
    store, records = _excluded_store(tmp_path)

    def read(name: str) -> None:
        if face == "view":
            dir_view(records).pages.read(name)
        else:
            store.content_reader().read(records / name)

    once: dict[Any, Any] = {}
    with scan_checks(once):
        with acting_as(_remote_reader(ALLOWED_SUBJECT)):
            read("a.md")
        with acting_as(_remote_reader("somebody-else")), pytest.raises(AccessDenied):
            read("b.md")


@pytest.mark.parametrize("op", ["put", "append", "delete"])
def test_only_a_keyed_read_is_answered_from_the_scan(tmp_path: Path, op: str) -> None:
    store, records = _excluded_store(tmp_path)
    ref = store.content_reader()._ref(records / "a.md")

    once: dict[Any, Any] = {}
    with acting_as(access.context.cli(request_id="r1")), scan_checks(once):
        store._plan(op, ref, None)
        store._plan(op, ref, None)

    assert [r["outcome"] for r in _audit(tmp_path)] == ["granted", "granted"]
    assert once == {}


def test_a_counted_keyed_read_is_counted_every_time(tmp_path: Path) -> None:
    store = _store(tmp_path, _config())
    records = _records(tmp_path)

    once: dict[Any, Any] = {}
    with acting_as(access.context.cli()), scan_checks(once):
        for name in ("a.md", "b.md", "c.md"):
            store.content_reader().read(records / name)
    ledger_bounds.flush()

    assert [r["count"] for r in _counted(_audit(tmp_path))] == [3]
    assert once == {}


def test_a_cache_entry_with_a_null_uid_is_rebuilt(
    tmp_path: Path, _no_ambient_serve_auth_env: Any
) -> None:
    server = _server(tmp_path, _people(tmp_path, FEW), None)
    args = {"uid": "p001", "entity_class": "person", "include_sensitive": True}
    _local_call(server, "read_entity", **args)
    (cache,) = [
        p
        for p in (tmp_path / "cache").rglob("*.json")
        if "key_fingerprint" in p.read_text("utf-8") and "p001-contact" in p.read_text("utf-8")
    ]
    stored = json.loads(cache.read_text(encoding="utf-8"))
    stored["records"]["p001-contact.md"][1] = None
    cache.write_text(json.dumps(stored), encoding="utf-8")

    error, text = _local_call(server, "read_entity", **args)

    assert error is False, text
    assert "p1@example.org" in text


@pytest.mark.parametrize("limit", [0, -1, 50])
def test_a_remote_listing_is_cut_at_the_cap_and_says_so(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
) -> None:
    from athenaeum import mcp_server

    monkeypatch.setattr(mcp_server, "REMOTE_ENUMERATE_CAP", 2)
    app = _server(tmp_path, _people(tmp_path, FEW), issuer)
    args: dict[str, Any] = {"entity_type": "person", "limit": limit}

    _, text = _call(app, issuer, "enumerate_entities", **args)
    first = json.loads(text)
    _, text = _call(app, issuer, "enumerate_entities", cursor=first["next_cursor"], **args)
    rest = json.loads(text)

    assert (len(first["hits"]), first["truncated"], first["limit_applied"]) == (2, True, 2)
    assert len(rest["hits"]) == 1
    assert "truncated" not in rest


def test_a_local_listing_has_no_cap(
    tmp_path: Path, _no_ambient_serve_auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import mcp_server

    monkeypatch.setattr(mcp_server, "REMOTE_ENUMERATE_CAP", 2)
    server = _server(tmp_path, _people(tmp_path, FEW), None)

    _, text = _local_call(server, "enumerate_entities", entity_type="person", limit=0)

    assert len(json.loads(text)["hits"]) == FEW
    assert "truncated" not in json.loads(text)


# -- the per-call audit log (athenaeum#4229) --------------------------------------------


def _audited(tmp_path: Path, issuer: _FakeIssuer, tool: str, **args: Any) -> Any:
    log = tmp_path / "remote-audit.jsonl"
    app = _server(tmp_path, _people(tmp_path, FEW), issuer, audit_log_path=log)
    decisions, _, _ = _rows_of(tmp_path, lambda: _call(app, issuer, tool, **args))
    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return lines, decisions


_READ = {"uid": "p001", "entity_class": "person"}


def _every_tool(app: Any, issuer: _FakeIssuer) -> list[str]:
    from tests.test_mcp_oauth_resource_server import _mcp_client

    async def go() -> list[str]:
        async with app.router.lifespan_context(app):
            async with _mcp_client(app, issuer.mint(sub=ALLOWED_SUBJECT)) as client:
                return [tool.name for tool in await client.list_tools()]

    with acting_as(access.context.serve()):
        return asyncio.run(go())


def test_no_tool_tells_a_remote_caller_of_a_failure_nobody_worded(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from fastmcp.tools.function_tool import FunctionTool

    app = _server(tmp_path, _people(tmp_path, FEW), issuer)
    names = _every_tool(app, issuer)
    secret = f"{tmp_path}/knowledge/wiki/p001.md"

    async def fail(self: Any, arguments: Any) -> Any:
        raise PermissionError(13, "Permission denied", secret)

    monkeypatch.setattr(FunctionTool, "run", fail)
    answers = {name: _call(app, issuer, name) for name in names}

    assert {"recall", "read_entity", "enumerate_entities", "remember"} <= set(names)
    # A tool the caller holds no right to is still refused before it runs.
    assert set(answers.values()) <= {
        (True, "athenaeum: the call failed; the server's log has the detail"),
        (True, "athenaeum: not-permitted"),
    }, answers
    assert secret in caplog.text


@pytest.mark.parametrize(
    "tool, args",
    [("enumerate_entities", {"entity_type": "person"}), ("read_entity", _READ_PAGE)],
)
def test_an_unreadable_page_names_no_path_to_a_remote_caller(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    tool: str,
    args: dict[str, Any],
) -> None:
    knowledge = _people(tmp_path, FEW)
    app = _server(tmp_path, knowledge, issuer)
    page = knowledge / "wiki" / "p001.md"
    page.chmod(0)

    error, text = _call(app, issuer, tool, **args)
    page.chmod(0o600)

    assert error is True
    assert text == "athenaeum: the call failed; the server's log has the detail"


def test_a_local_caller_keeps_the_detail_of_a_failure(
    tmp_path: Path, _no_ambient_serve_auth_env: Any
) -> None:
    knowledge = _people(tmp_path, FEW)
    server = _server(tmp_path, knowledge, None)
    page = knowledge / "wiki" / "p001.md"
    page.chmod(0)

    error, text = _local_call(server, "enumerate_entities", entity_type="person")
    page.chmod(0o600)

    assert error is True
    assert "p001.md" in text


@pytest.mark.parametrize(
    "tool, args, answer",
    [
        ("read_entity", _READ_PAGE, "athenaeum: the call could not be recorded"),
        ("remember", {"content": "A note."}, "athenaeum: the call could not be recorded"),
    ],
)
def test_an_audit_log_inside_a_store_is_refused_without_its_path(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    tool: str,
    args: dict[str, Any],
    answer: str,
) -> None:
    knowledge = _people(tmp_path, FEW)
    log = knowledge / "wiki" / "remote-audit.jsonl"  # the local face refuses a store
    app = _server(tmp_path, knowledge, issuer, audit_log_path=log)

    assert _call(app, issuer, tool, **args) == (True, answer)


def test_an_unwritable_audit_log_tells_a_permitted_caller_nothing_of_this_disk(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    log = tmp_path / "remote-audit.jsonl"
    app = _server(tmp_path, _people(tmp_path, FEW), issuer, audit_log_path=log)
    log.mkdir()  # nothing can be appended to it

    error, text = _call(app, issuer, "read_entity", **_READ)

    assert (error, text) == (True, "athenaeum: the call could not be recorded")


def test_a_refusal_the_audit_log_cannot_take_is_still_answered_as_one(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _person_config()
    config["access"]["roles"]["remote"] = ["read"]  # holds write nowhere
    monkeypatch.setitem(globals(), "_person_config", lambda: config)
    log = tmp_path / "remote-audit.jsonl"
    app = _server(tmp_path, _people(tmp_path, FEW), issuer, audit_log_path=log)
    log.mkdir()  # nothing can be appended to it

    decisions, _, (error, text) = _rows_of(
        tmp_path, lambda: _call(app, issuer, "remember", content="A note.")
    )

    assert error is True
    assert text == "athenaeum: not-permitted"
    assert [r["outcome"] for r in decisions].count("denied") == 1

def test_an_audit_line_carries_the_request_id_of_its_decision_rows(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    (line,), decisions = _audited(tmp_path, issuer, "read_entity", **_READ)

    assert line["outcome"] == "ok"
    assert line["request_id"]
    assert line["request_id"] in {row["request_id"] for row in decisions}


def test_a_call_refused_before_its_tool_runs_leaves_a_line(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    args = {"question": "Blue?", "context": "lab", "entity": "Lab"}

    (line,), decisions = _audited(tmp_path, issuer, "raise_decision", **args)

    assert (line["tool"], line["outcome"], line["reason"]) == (
        "raise_decision",
        "refused",
        "not_permitted",
    )
    assert line["sub"] == ALLOWED_SUBJECT
    assert line["request_id"] in {row["request_id"] for row in decisions}
    assert "Blue?" not in json.dumps(line)


@pytest.mark.parametrize(
    "raised, outcome, reason",
    [
        (AccessDenied("read", "wiki", "no-grant"), "refused", "not_permitted"),
        (ValueError("broken"), "error", "ValueError"),
    ],
)
def test_a_refusal_inside_a_tool_is_told_from_a_failure(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
    outcome: str,
    reason: str,
) -> None:
    from athenaeum import mcp_server

    def fail(*_a: Any, **_k: Any) -> str:
        raise raised

    monkeypatch.setattr(mcp_server, "entity_read", fail)

    (line,), _ = _audited(tmp_path, issuer, "read_entity", **_READ)

    assert (line["outcome"], line["reason"]) == (outcome, reason)


def _wide_server(tmp_path: Path, knowledge: Path, issuer: _FakeIssuer, monkeypatch: Any) -> Any:
    """A server whose remote caller holds every right the recipe can give."""
    from tests import test_access_scan_rows as rows

    config = _person_config()
    del config["access"]
    monkeypatch.setattr(rows, "_person_config", lambda: config)
    return _server(tmp_path, knowledge, issuer)


def test_no_answer_of_a_tool_holds_a_path_of_the_server(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _wide_server(tmp_path, _people(tmp_path, FEW), issuer, monkeypatch)
    calls: list[tuple[str, dict[str, Any]]] = [
        (name, {}) for name in _every_tool(app, issuer)
    ]
    calls += [
        ("remember", {"content": "A note."}),
        ("recall", {"query": "Person"}),
        ("raise_decision", {"question": "Which?", "context": "Two pages.", "entity": "p001"}),
        ("resolve_question", {"id": "nope", "answer": "yes"}),
        ("resolve_merge", {"id": "nope", "decision": "approve"}),
    ]

    async def go() -> list[tuple[str, tuple[bool, str]]]:
        from tests.test_mcp_oauth_resource_server import _mcp_client

        found = []
        async with app.router.lifespan_context(app):
            async with _mcp_client(app, issuer.mint(sub=ALLOWED_SUBJECT)) as client:
                for name, args in calls:
                    got = await client.call_tool(name, args, raise_on_error=False)
                    text = "".join(getattr(c, "text", "") for c in got.content)
                    # clients read the structured part, so it is held to the same
                    structured.append((name, json.dumps(got.structured_content)))
                    found.append((name, (got.is_error, text)))
        return found

    structured: list[tuple[str, str]] = []
    with acting_as(access.context.serve()):
        answers = asyncio.run(go())

    saved = [text for name, (_, text) in answers if name == "remember" and "Saved" in text]
    assert saved and saved[0].startswith("Saved to raw/"), answers
    assert [(n, t) for n, (_, t) in answers if str(tmp_path) in t] == []
    assert any("Saved to raw/" in part for _, part in structured), structured
    assert [(n, t) for n, t in structured if str(tmp_path) in t] == []


def test_a_missing_wiki_folder_is_named_to_no_remote_caller(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    knowledge = _people(tmp_path, FEW)
    app = _server(tmp_path, knowledge, issuer)
    (knowledge / "wiki").rename(tmp_path / "moved")

    assert _call(app, issuer, "recall", query="x") == (False, "Wiki directory not found.")


@pytest.mark.parametrize("remote", [True, False], ids=["remote", "local"])
def test_a_routing_error_is_told_to_the_local_caller_only(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    remote: bool,
) -> None:
    from athenaeum import storage

    knowledge = _people(tmp_path, FEW)
    server = _server(tmp_path, knowledge, issuer if remote else None)

    def fail(*_a: Any, **_k: Any) -> Any:
        raise storage.SensitivityRoutingError(f"cannot write {knowledge}/vault/a.md")

    # setitem, not setattr: the name is resolved lazily, and an undone setattr would
    # leave it set on the package for every later test.
    monkeypatch.setitem(vars(storage), "screen_note_for_intake", fail)
    content = "Mail p9@example.org."
    if remote:
        answer = _call(server, issuer, "remember", content=content)
        assert answer == (False, "Error: value routing failed, nothing was written")
    else:
        assert "vault/a.md" in _local_call(server, "remember", content=content)[1]


def test_a_refusal_has_one_text_on_an_install_without_a_policy_too(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp.tools.function_tool import FunctionTool

    from athenaeum import storage

    app = _wide_server(tmp_path, _people(tmp_path, FEW), issuer, monkeypatch)

    async def refuse(self: Any, arguments: Any) -> Any:
        raise storage.AccessDenied("read", "vault", "not yours to read")

    monkeypatch.setattr(FunctionTool, "run", refuse)

    error, text = _call(app, issuer, "recall", query="x")

    assert error is True
    assert text == "athenaeum: not-permitted"


def test_a_token_without_the_scope_is_told_so(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    from tests.test_mcp_oauth_resource_server import DEFAULT_READ_SCOPE, _mcp_client

    app = _server(tmp_path, _people(tmp_path, FEW), issuer)

    async def go() -> Any:
        async with app.router.lifespan_context(app):
            token = issuer.mint(sub=ALLOWED_SUBJECT, scope=DEFAULT_READ_SCOPE)
            async with _mcp_client(app, token) as client:
                return await client.call_tool(
                    "remember", {"content": "A note."}, raise_on_error=False
                )

    with acting_as(access.context.serve()):
        result = asyncio.run(go())
    text = "".join(getattr(c, "text", "") for c in result.content)

    assert result.is_error
    assert "the call failed" not in text


@pytest.mark.parametrize(
    "text, shown",
    [
        ("/data/raw/a.md", "raw/a.md"),
        ("saved to '/data/raw/a.md'", "saved to 'raw/a.md'"),
        ('in "/data"', 'in "."'),
        ("under /data", "under ."),
        ("not in /data: stop", "not in .: stop"),
        ("(see /data).", "(see .)."),
        ("<file:///data>", "<.>"),
        ("/data.base/a", "/data.base/a"),
        ("/data:8080", "/data:8080"),
        ("file:///data/raw/a.md", "raw/a.md"),
        ('{"text": "one\\n/data/raw/a.md"}', '{"text": "one\\nraw/a.md"}'),
        ("https://example.com/data/report", "https://example.com/data/report"),
        ("/database/a.md", "/database/a.md"),
        ("/data-backup/x.md", "/data-backup/x.md"),
        ("/srv/data/x.md", "/srv/data/x.md"),
        ("../data/x.md", "../data/x.md"),
        ("metadata/data/x", "metadata/data/x"),
    ],
)
def test_only_the_root_itself_is_taken_out_of_an_answer(text: str, shown: str) -> None:
    from athenaeum.mcp_server import _without_server_paths

    assert _without_server_paths({"a": [text]}, [("/data", "")]) == {"a": [shown]}


def test_text_the_caller_sent_comes_back_unchanged(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    knowledge = _people(tmp_path, FEW)
    app = _wide_server(tmp_path, knowledge, issuer, monkeypatch)
    sent = f"see {knowledge}/wiki/p001.md"

    error, text = _call(
        app, issuer, "raise_decision", question=sent, context=sent, entity="p001"
    )

    assert error is False, text
    assert sent in text


def test_a_root_reached_by_a_link_is_taken_out_under_either_name(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "linked").symlink_to(tmp_path / "real")
    app = _wide_server(tmp_path, _people(tmp_path / "linked", FEW), issuer, monkeypatch)

    error, text = _call(app, issuer, "remember", content="A note.")

    assert error is False, text
    assert text.startswith("Saved to raw/")


def test_a_read_with_no_wiki_folder_says_so(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    knowledge = _people(tmp_path, FEW)
    app = _server(tmp_path, knowledge, issuer)
    (knowledge / "wiki").rename(tmp_path / "moved")

    error, text = _call(app, issuer, "read_entity", uid="p001", entity_class="person")

    assert json.loads(text) == {"ok": False, "error": "Wiki directory not found."}
