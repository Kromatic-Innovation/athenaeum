# SPDX-License-Identifier: Apache-2.0
"""The owner's own engine reads are counted under an ``access:`` policy too (athenaeum#4171).

The policy used throughout is the published "single owner, one remote identity"
recipe, loaded from the guide. Every ledger is built with the real writers in a
temporary directory.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access
from athenaeum.access import admin
from athenaeum.access.policy import Policy
from athenaeum.access.vocab import Channel
from athenaeum.request_context import (
    RequestContext,
    acting_as,
    current_caller,
    internal_listing,
)
from athenaeum.storage import DEFAULT_ADAPTER_NAME, facade_for, ledger_bounds, local
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.facade import open_store
from tests.store_support import unopened_store
from tests.test_access_serve_policy import _recipe
from tests.test_mcp_oauth_resource_server import (
    ALLOWED_SUBJECT,
    ISSUER,
    STRANGER_SUBJECT,
    _FakeIssuer,
)
from tests.test_mcp_oauth_resource_server import (
    _no_ambient_serve_auth_env as _env_fixture,
)
from tests.test_mcp_oauth_resource_server import (
    issuer as _issuer_fixture,
)

_no_ambient_serve_auth_env = _env_fixture
issuer = _issuer_fixture

MAIN = DEFAULT_ADAPTER_NAME
EXCLUDED = "excluded"
ENGINE = ("cli", "scheduled", "librarian")


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    local._reset_store_locations()
    yield
    ledger_bounds._reset()
    local._reset_store_locations()


def _config(
    ledgers: dict[str, Any] | None = None,
    stores: dict[str, dict[str, Any]] | None = None,
    **policy: Any,
) -> dict[str, Any]:
    config = {"storage": {"history": "none"}, **_recipe("single-owner-policy")}
    config["access"].update(policy)
    for name, extra in (stores or {}).items():
        config["access"]["stores"][name].update(extra)
    if ledgers is not None:
        config["access_ledgers"] = ledgers
    return config


def _knowledge(tmp_path: Path) -> Path:
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True, exist_ok=True)
    (knowledge / "raw").mkdir(exist_ok=True)
    principals = _recipe("single-owner-principals")
    principals["people"][0]["identities"] = [{"iss": ISSUER, "sub": ALLOWED_SUBJECT}]
    (knowledge / "principals.yaml").write_text(json.dumps(principals), encoding="utf-8")
    return knowledge


def _store(tmp_path: Path, config: dict[str, Any]) -> Any:
    root, cache = _knowledge(tmp_path), tmp_path / "cache"
    # A server passes its own vault read check; here the policy is the whole answer.
    authz = access.authorizer(
        config, root, cache_dir=cache, vault_read_allowed=lambda _caller, _location: True
    )
    assert isinstance(authz.policy, Policy), authz.policy
    store = open_store(config, root, create=True, cache_dir=cache, authorizer=authz)
    # As a server does while it starts: read the registry now, then drop the rows
    # that reading it made, so each test sees only what it asks for.
    with acting_as(access.context.cli()):
        authz.preload_principals()
    ledger_bounds._reset()
    shutil.rmtree(cache, ignore_errors=True)
    return store


def _rows(tmp_path: Path, chain: str | None) -> list[dict[str, Any]]:
    log = ledger_bounds.Segments(tmp_path / "cache", chain)
    return [json.loads(line) for line in log.iter_lines() if line]


def _decisions(tmp_path: Path) -> list[dict[str, Any]]:
    return _rows(tmp_path, "main")


def _audit(tmp_path: Path) -> list[dict[str, Any]]:
    return _rows(tmp_path, None)


def _counted(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        r for r in rows if "count" in r or str(r.get("reason_ref", "")).startswith("own-reads/")
    ]


@pytest.mark.parametrize("name", ENGINE)
def test_the_owners_own_engine_reads_are_counted_under_the_recipe(
    tmp_path: Path, name: str
) -> None:
    store = _store(tmp_path, _config())
    caller = RequestContext.system(name)
    for _ in range(5):
        store._gate(caller, "read", [MAIN])
        store._gate(caller, "read", [EXCLUDED])
    assert _decisions(tmp_path) == [] and _audit(tmp_path) == []
    ledger_bounds.flush()

    decisions = _decisions(tmp_path)
    assert sorted((r["resource"], r["reason_ref"].split("/since:")[0]) for r in decisions) == [
        ("loc:excluded", "own-reads/op:read/count:5"),
        ("loc:wiki-markdown-embedded", "own-reads/op:read/count:5"),
    ]
    assert [(r["location"], r["count"]) for r in _audit(tmp_path)] == [(EXCLUDED, 5)]


#: Every caller that is not the local owner's own engine read, and the location it asks for.
_CLI = RequestContext.system("cli")
NOT_COUNTED: list[tuple[str, RequestContext]] = [
    ("hook", access.context.hook()),
    ("hand-edit", access.context.hand_edit()),
    ("serve", access.context.serve()),
    ("unattributed", RequestContext.system("unattributed")),
    ("stdio", access.context.stdio("editor")),
    ("remote-person", access.context.http((ISSUER, ALLOWED_SUBJECT), "client")),
    ("remote-unmapped", access.context.http((ISSUER, STRANGER_SUBJECT), "client")),
    ("anonymous", access.context.http(None, None, verified=False)),
    ("file-drop", access.context.file_drop()),
    ("cli-for-a-request", access.context.cli(request_id="r1")),
    ("cli-for-a-person", replace(_CLI, on_behalf_of="ada")),
    ("cli-over-http", replace(_CLI, channel="http")),
    ("cli-from-a-host", replace(_CLI, host="editor")),
    ("cli-with-a-session", replace(_CLI, session="s")),
]


#: The callers above the recipe refuses on both locations.
REFUSED = {"serve", "unattributed", "remote-unmapped", "anonymous", "file-drop"}


@pytest.mark.parametrize("operator", [None, "me-remote"])
@pytest.mark.parametrize("who, caller", NOT_COUNTED, ids=[n for n, _ in NOT_COUNTED])
def test_nobody_elses_read_is_ever_counted(
    tmp_path: Path, who: str, caller: RequestContext, operator: str | None
) -> None:
    extra = {} if operator is None else {"operator": operator}
    store = _store(tmp_path, _config(**extra))
    for location in (MAIN, EXCLUDED):
        for _ in range(2):
            try:
                store._gate(caller, "read", [location])
            except AccessDenied:
                pass
    assert ledger_bounds.pending() == 0
    main = "denied" if who in REFUSED else "granted"
    # the recipe's remote sign-in reads the wiki and nothing else, unless it is
    # named as the operator
    excluded = "denied" if who == "remote-person" and operator is None else main
    assert [r["outcome"] for r in _decisions(tmp_path)] == [main] * 2 + [excluded] * 2
    assert [r["outcome"] for r in _audit(tmp_path)] == [excluded] * 2
    assert _counted(_decisions(tmp_path) + _audit(tmp_path)) == []


def test_a_listing_made_while_serving_a_request_is_rows(tmp_path: Path) -> None:
    store = _store(tmp_path, _config())
    for outer in (access.context.stdio("editor"), access.context.hook()):
        with acting_as(outer), internal_listing() as caller:
            store._gate(caller, "list", [EXCLUDED])
    assert ledger_bounds.pending() == 0
    assert [r["outcome"] for r in _audit(tmp_path)] == ["granted"] * 2


def test_the_owners_writes_and_refusals_are_rows(tmp_path: Path) -> None:
    config = _config()
    config["access"]["grants"] = [
        {"to": "owner", "rights": ["read", "compile"], "on": [EXCLUDED]}
    ]
    store = _store(tmp_path, config)
    for _ in range(2):
        store._gate(_CLI, "put", [EXCLUDED])
        with pytest.raises(AccessDenied):
            store._gate(_CLI, "read", [MAIN])
    assert ledger_bounds.pending() == 0 and len(_decisions(tmp_path)) == 4
    assert sorted(r["outcome"] for r in _decisions(tmp_path)) == ["denied"] * 2 + ["granted"] * 2


def test_rows_can_still_be_asked_for_under_a_policy(tmp_path: Path) -> None:
    store = _store(tmp_path, _config({"own_reads": "rows"}))
    for _ in range(3):
        store._gate(_CLI, "read", [EXCLUDED])
    assert [r["outcome"] for r in _decisions(tmp_path) + _audit(tmp_path)] == ["granted"] * 6


@pytest.mark.parametrize("own_reads", [None, "counts"])
def test_a_store_that_writes_audit_reads_true_keeps_its_rows(
    tmp_path: Path, own_reads: str | None
) -> None:
    ledgers = None if own_reads is None else {"own_reads": own_reads}
    store = _store(tmp_path, _config(ledgers, stores={"excluded": {"audit_reads": True}}))
    for _ in range(3):
        store._gate(_CLI, "read", [EXCLUDED])
        store._gate(_CLI, "read", [MAIN])  # the other store says nothing: counted
    assert [r["resource"] for r in _decisions(tmp_path)] == ["loc:excluded"] * 3
    assert {r["outcome"] for r in _decisions(tmp_path) + _audit(tmp_path)} == {"granted"}
    assert len(_audit(tmp_path)) == 3 and _counted(_audit(tmp_path)) == []
    ledger_bounds.flush()
    assert [r["resource"] for r in _counted(_decisions(tmp_path))] == [
        "loc:wiki-markdown-embedded"
    ]


def test_a_store_that_writes_audit_reads_false_is_as_before(tmp_path: Path) -> None:
    off = {"audit_reads": False}
    store = _store(tmp_path, _config(stores={"main": off, "excluded": off}))
    for _ in range(3):
        store._gate(_CLI, "read", [MAIN])
        store._gate(_CLI, "read", [EXCLUDED])
    ledger_bounds.flush()
    # an ordinary read is not logged; a sensitive read cannot be turned off
    assert [(r["resource"], r["reason_ref"].split("/since:")[0]) for r in _decisions(tmp_path)] == [
        ("loc:excluded", "own-reads/op:read/count:3")
    ]
    assert [r["count"] for r in _audit(tmp_path)] == [3]


def test_doctor_says_which_stores_keep_a_row_per_own_read(tmp_path: Path) -> None:
    from athenaeum import doctor

    cache = tmp_path / "cache"
    plain = doctor.check_access_ledgers(cache, _config()).detail
    assert "own reads recorded as counts" in plain and "audit_reads" not in plain
    asked = _config(stores={"excluded": {"audit_reads": True}, "main": {"audit_reads": False}})
    detail = doctor.check_access_ledgers(cache, asked).detail
    assert "own reads recorded as counts, except as rows on excluded (audit_reads: true)" in detail
    rows = _config({"own_reads": "rows"}, stores={"excluded": {"audit_reads": True}})
    assert "own reads recorded as rows" in doctor.check_access_ledgers(cache, rows).detail


def test_a_store_opened_without_the_policys_authorizer_writes_rows(tmp_path: Path) -> None:
    store = open_store(_config(), _knowledge(tmp_path), create=True, cache_dir=tmp_path / "cache")
    for _ in range(3):
        store._gate(_CLI, "read", [EXCLUDED])
    assert ledger_bounds.pending() == 0
    assert [r["outcome"] for r in _audit(tmp_path)] == ["granted"] * 3


def test_an_audit_ledger_that_stops_opening_does_not_refuse_the_owner(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, _config())
    ledger = tmp_path / "cache" / "access-audit.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.touch()  # a counted read asks, and does not create it (athenaeum#3181)
    store._gate(_CLI, "read", [EXCLUDED])
    ledger.unlink()
    ledger.mkdir()
    store._gate(_CLI, "read", [EXCLUDED])
    assert ledger.is_dir()  # nothing was written, and the owner's read went on


@pytest.mark.parametrize("mid_window", [False, True])
def test_an_audit_lock_that_cannot_be_opened_does_not_refuse_the_owner(
    tmp_path: Path, mid_window: bool
) -> None:
    store = _store(tmp_path, _config())
    if mid_window:
        store._gate(_CLI, "read", [EXCLUDED])
    lock = tmp_path / "cache" / "access-audit.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    if lock.is_file():
        lock.unlink()
    lock.mkdir()
    store._gate(_CLI, "read", [EXCLUDED])


def test_the_owners_break_glass_read_is_a_row_in_both_ledgers(tmp_path: Path) -> None:
    config = _config(operator="person:ada")
    config["access"]["grants"] = [
        {"to": "owner", "rights": ["break-glass"], "on": ["excluded"]},
        {"to": "owner", "rights": ["read"], "on": ["main"]},
    ]
    store = _store(tmp_path, config)
    with pytest.raises(AccessDenied):
        store._gate(_CLI, "read", [EXCLUDED])
    admin.grant(
        store._authorizer,
        access.context.cli(),
        to="person:ada",
        store="excluded",
        expires="4h",
        approver="person:cleo",
        reason="test",
        cache_dir=tmp_path / "cache",
    )
    decisions, audit = len(_decisions(tmp_path)), len(_audit(tmp_path))
    for _ in range(2):
        store._gate(_CLI, "read", [EXCLUDED])
    assert ledger_bounds.pending() == 0
    assert [r["reason"] for r in _decisions(tmp_path)[decisions:]] == ["granted-break-glass"] * 2
    assert [r["outcome"] for r in _audit(tmp_path)[audit:]] == ["granted"] * 2
    assert _counted(_audit(tmp_path)) == []


def test_a_read_the_viewer_makes_while_answering_is_a_row(tmp_path: Path) -> None:
    import threading
    import urllib.request

    from athenaeum import _cmd_viewer

    store = _store(tmp_path, _config())

    def read(self: Any) -> None:
        store._gate(current_caller(), "read", [EXCLUDED])
        self._reject(200, "read")

    server = _cmd_viewer.make_server(
        session_id=None, path=tmp_path / "knowledge", cache_dir=tmp_path / "cache", port=0
    )
    server.RequestHandlerClass.do_GET = read  # type: ignore[method-assign]
    url = f"http://127.0.0.1:{server.server_address[1]}/data.json"
    with acting_as(access.context.cli()):
        # the server answers on this thread, as the command does, so it has the caller
        client = threading.Thread(target=lambda: urllib.request.urlopen(url, timeout=10).read())
        client.start()
        server.handle_request()
        client.join(10)
    server.server_close()
    assert ledger_bounds.pending() == 0
    (row,) = _audit(tmp_path)
    assert row["request_id"].startswith("viewer-")


# -- the served surface ----------------------------------------------------------------


def _served(tmp_path: Path, issuer: _FakeIssuer) -> Any:
    """The recipe served over HTTP, plus one grant so the remote person reads contacts."""
    from athenaeum import pii
    from athenaeum.mcp_server import create_server
    from tests.test_mcp_oauth_resource_server import _serve_auth

    knowledge = _knowledge(tmp_path)
    cache = tmp_path / "cache"
    config = _config()
    config["storage"]["mapping"] = {"pii": EXCLUDED}
    config["search_backend"] = "keyword"
    config["access"]["grants"].append(
        {"to": "person:me-remote", "role": "remote", "on": [EXCLUDED]}
    )
    (knowledge / "wiki" / "alex.md").write_text(
        "---\nuid: alex\nname: Alex Widget\ntype: person\n---\n\nNotes.\n", encoding="utf-8"
    )
    records = pii.contacts_surface_root(unopened_store(knowledge), config)
    records.mkdir(parents=True, exist_ok=True)
    (records / "alex-contact.md").write_text(
        "---\nuid: alex\npii: true\nemails:\n  - alex@example.org\n---\n\nData.\n",
        encoding="utf-8",
    )
    auth = _serve_auth(allowed_identities=frozenset({ALLOWED_SUBJECT}))
    with acting_as(access.context.serve()), access.authorizing():
        server = create_server(
            facade_for(knowledge, config),
            cache_dir=cache,
            config=config,
            transport="http",
            serve_auth=auth,
            jwks_http_client=issuer.http_client(),
        )
    return server.http_app(path="/mcp"), knowledge


def _call(app: Any, issuer: _FakeIssuer, tool: str, **args: Any) -> Any:
    import asyncio

    from tests.test_mcp_oauth_resource_server import _mcp_client

    token = issuer.mint(sub=ALLOWED_SUBJECT)

    async def go() -> Any:
        async with app.router.lifespan_context(app):
            async with _mcp_client(app, token) as client:
                result = await client.call_tool(tool, args, raise_on_error=False)
                return result.is_error, "".join(getattr(c, "text", "") for c in result.content)

    with acting_as(access.context.serve()):
        return asyncio.run(go())


@pytest.mark.parametrize(
    "tool, args",
    [
        ("recall", {"query": "alex@example.org"}),
        ("read_entity", {"entity_class": "pii", "uid": "alex"}),
    ],
)
def test_a_remote_caller_cannot_get_its_reads_summarised(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    args: dict[str, Any],
) -> None:
    from athenaeum.access import authorization

    app, knowledge = _served(tmp_path, issuer)
    ledger_bounds.flush()  # what building the server read, as the operator
    # Make the request re-read the principals registry, which is read as the operator.
    monkeypatch.setattr(authorization, "REGISTRY_RECHECK_SECONDS", 0.0)
    registry = knowledge / "principals.yaml"
    registry.write_text(registry.read_text(encoding="utf-8") + "\n\n", encoding="utf-8")
    decisions, audit = len(_decisions(tmp_path)), len(_audit(tmp_path))

    error, text = _call(app, issuer, tool, **args)
    assert not error, text
    assert ledger_bounds.pending() == 0, "nothing the request read is waiting to be counted"
    assert len(_decisions(tmp_path)) > decisions and len(_audit(tmp_path)) > audit
    new = _decisions(tmp_path)[decisions:] + _audit(tmp_path)[audit:]
    assert _counted(new) == []
    # one id for the call, in both ledgers, internal listings included; a second
    # call has another one
    (first,) = {r.get("request_id") for r in new}
    assert first and first != "served-request"
    decisions, audit = len(_decisions(tmp_path)), len(_audit(tmp_path))
    _call(app, issuer, tool, **args)
    (second,) = {r.get("request_id") for r in _decisions(tmp_path)[decisions:]} | {
        r.get("request_id") for r in _audit(tmp_path)[audit:]
    }
    assert second and second != first


def test_a_registry_read_made_by_a_remote_tools_list_is_a_row(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from athenaeum.access import authorization
    from tests.test_mcp_oauth_resource_server import _mcp_client

    app, knowledge = _served(tmp_path, issuer)
    ledger_bounds.flush()
    monkeypatch.setattr(authorization, "REGISTRY_RECHECK_SECONDS", 0.0)
    registry = knowledge / "principals.yaml"
    registry.write_text(registry.read_text(encoding="utf-8") + "\n\n", encoding="utf-8")
    decisions = len(_decisions(tmp_path))
    token = issuer.mint(sub=ALLOWED_SUBJECT)

    async def go() -> Any:
        async with app.router.lifespan_context(app):
            async with _mcp_client(app, token) as client:
                return await client.list_tools()

    with acting_as(access.context.serve()):
        assert asyncio.run(go())
    assert ledger_bounds.pending() == 0
    assert len(_decisions(tmp_path)) > decisions, "the registry was read again"
    assert _counted(_decisions(tmp_path)[decisions:]) == []


# -- more than one person --------------------------------------------------------------


@pytest.mark.parametrize("channel", [c.value for c in Channel])
@pytest.mark.parametrize("who", ["person:ada", "service:bot", "agent-of-ada"])
def test_another_persons_read_is_a_row_on_every_channel(
    tmp_path: Path, who: str, channel: str
) -> None:
    config = _config()
    config["access"]["grants"] += [
        {"to": "person:ada", "rights": ["read"], "on": ["main", "excluded"]},
        {"to": "service:bot", "rights": ["read"], "on": ["main", "excluded"]},
    ]
    store = _store(tmp_path, config)
    registry = tmp_path / "knowledge" / "principals.yaml"
    registry.write_text(
        json.dumps(
            {
                "version": 2,
                "people": [{"id": "ada", "identities": [{"iss": ISSUER, "sub": "ada"}]}],
                "services": [
                    {"id": "bot", "owner": "ada", "identities": [{"iss": ISSUER, "sub": "bot"}]}
                ],
            }
        ),
        encoding="utf-8",
    )
    with acting_as(access.context.cli()):
        store._authorizer.preload_principals()
    ledger_bounds._reset()
    shutil.rmtree(tmp_path / "cache", ignore_errors=True)
    sub = {"person:ada": "ada", "service:bot": "bot", "agent-of-ada": "ada"}[who]
    caller = RequestContext(
        principal=(ISSUER, sub),
        identity_key=(ISSUER, sub),
        kind="agent" if who == "agent-of-ada" else who.split(":")[0],
        transport="mcp",
        channel=channel,
        proof="token-verified",
    )
    for location in (MAIN, EXCLUDED):
        store._gate(caller, "read", [location])
    assert ledger_bounds.pending() == 0
    assert [r["outcome"] for r in _decisions(tmp_path)] == ["granted"] * 2
    assert [r["outcome"] for r in _audit(tmp_path)] == ["granted"]
