# SPDX-License-Identifier: Apache-2.0
"""The access module as the storage facade's authorizer (athenaeum#3292).

Covers the acceptance criteria of athenaeum#3292: a denying decision stops the
call before any backend is touched (a spy backend), every entry point sets a
full request context, unknown system names are refused, and a single-user
install keeps exactly today's answers.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access
from athenaeum.access import authorization
from athenaeum.access.audit import AuditUnwritable
from athenaeum.access.vocab import Channel, IdentityProof, PrincipalKind, Right
from athenaeum.request_context import RequestContext, acting_as, current_caller
from athenaeum.storage import local
from athenaeum.storage.authz import (
    AccessDenied,
    DefaultAuthorizer,
    current_authorizer_factory,
    using_authorizer,
)
from athenaeum.storage.facade import facade_for, open_store
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
from tests.test_mcp_oauth_resource_server import (
    _no_ambient_serve_auth_env as _env_fixture,
)
from tests.test_mcp_oauth_resource_server import (
    issuer as _issuer_fixture,
)

_no_ambient_serve_auth_env = _env_fixture
issuer = _issuer_fixture

MAIN = DEFAULT_ADAPTER_NAME

#: An ``access:`` block: anyone reads the main store, the owner compiles and approves.
ACCESS: dict[str, Any] = {
    "version": 2,
    "operator": "person:ada",
    "stores": {"main": {"location": MAIN}},
    "grants": [
        {"to": "anyone", "rights": ["read"], "on": "main"},
        {"to": "owner", "rights": ["read", "compile", "approve"], "on": "main"},
    ],
}

OFF = {"embedded": False, "recallable": False, "merge_eligible": False}
VAULT: dict[str, Any] = {
    "backend": "memory",
    "surface_root": "vault",
    "sensitive": True,
    "corpus_policy": OFF,
}


def _config(*, policy: bool, vault: bool = False) -> dict[str, Any]:
    storage: dict[str, Any] = {"history": "none"}
    if vault:
        storage["adapters"] = {"vault": dict(VAULT)}
    config: dict[str, Any] = {"storage": storage}
    if policy:
        config["access"] = json.loads(json.dumps(ACCESS))
    return config


class _SpyBackend:
    """Wraps a backend and records every call made on it."""

    def __init__(self, inner: Any, calls: list[str]) -> None:
        self._inner = inner
        self._calls = calls
        self.capabilities = inner.capabilities

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._inner, name)
        if not callable(target):
            return target

        def call(*a: Any, **k: Any) -> Any:
            self._calls.append(name)
            return target(*a, **k)

        return call


def _store(tmp_path: Path, config: dict[str, Any]) -> Any:
    root = tmp_path / "knowledge"
    cache = tmp_path / "cache"
    store = open_store(
        config,
        root,
        create=True,
        cache_dir=cache,
        authorizer=access.authorizer(config, root, cache_dir=cache),
    )
    return store


def _spy(store: Any) -> list[str]:
    calls: list[str] = []
    for loc in store._locations.values():
        loc.backend = _SpyBackend(loc.backend, calls)
    return calls


def _rows(tmp_path: Path) -> list[dict[str, Any]]:
    led = local.ledger("access_decision_log", cache_dir=tmp_path / "cache", key="main")
    return list(led.iter_reversed())[::-1]


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    local._reset_store_locations()
    yield
    local._reset_store_locations()


# -- a denial stops the call before any backend is touched ----------------------


def test_a_policy_denial_stops_the_call_before_any_backend(tmp_path: Path) -> None:
    store = _store(tmp_path, _config(policy=True))
    calls = _spy(store)
    with acting_as(RequestContext.system("unattributed")):
        for action in (
            lambda: store.pages.put("a.md", b"x"),
            lambda: store.pages.delete("a.md"),
            lambda: store.queue.answer("_pending_questions.md", b"x"),
        ):
            with pytest.raises(AccessDenied) as caught:
                action()
            assert caught.value.reason == "not-permitted" or caught.value.reason == (
                "unknown-principal"
            )
    assert calls == []
    rows = _rows(tmp_path)
    assert rows and all(row["outcome"] == "denied" for row in rows)
    assert {row["right"] for row in rows} == {"compile", "approve"}


def test_the_log_row_is_written_before_the_backend_and_an_unwritable_log_denies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path, _config(policy=True))
    calls = _spy(store)
    order: list[str] = []
    real = authorization.log_decision

    def logging_first(**fields: Any) -> Any:
        order.append(f"log:{fields['right']}")
        assert calls == []  # no backend was reached before the row
        return real(**fields)

    monkeypatch.setattr(authorization, "log_decision", logging_first)
    with acting_as(access.context.cli()):
        store.pages.put("a.md", b"x")
    assert order == ["log:compile"] and calls

    def unwritable(**_fields: Any) -> Any:
        raise AuditUnwritable("the access decision log is unwritable: test")

    monkeypatch.setattr(authorization, "log_decision", unwritable)
    calls.clear()
    # Anyone but the owner on this machine: here an anonymous request, which the
    # policy lets read. (The owner's local work is covered in
    # tests/test_access_serve_policy.py.)
    with acting_as(access.context.http(None, None, verified=False)):
        with pytest.raises(AccessDenied) as caught:
            store.pages.read("a.md")
    assert caught.value.reason == "audit-unwritable"
    assert calls == []


def test_a_single_user_install_keeps_its_writes_when_the_log_is_unwritable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(tmp_path, _config(policy=False))
    calls = _spy(store)

    def unwritable(**_fields: Any) -> Any:
        raise AuditUnwritable("the access decision log is unwritable: test")

    monkeypatch.setattr(authorization, "log_decision", unwritable)
    with caplog.at_level("WARNING", logger=authorization.__name__):
        with acting_as(access.context.cli()):
            store.pages.put("a.md", b"x")  # today's answer: the owner writes
        with acting_as(RequestContext.system("nobody")):
            with pytest.raises(AccessDenied) as caught:  # today's refusal stands too
                store.pages.put("b.md", b"y")
    assert "unknown system caller" in str(caught.value)
    assert calls.count("put") == 1
    assert "access decision not logged" in caplog.text


def _registry_with_bob() -> Any:
    from athenaeum.access.principals import Link, Principal, PrincipalRegistry

    return PrincipalRegistry(
        version=2,
        principals=(Principal(id="person:bob", label="Bob", kind="person"),),
        links=(Link(identity_key=("https://idp.example", "bob"), principal_id="person:bob"),),
    )


def test_an_agent_is_known_exactly_when_its_person_resolves(tmp_path: Path) -> None:
    authz = authorization.AccessAuthorizer(
        _config(policy=True),
        tmp_path,
        cache_dir=tmp_path / "cache",
        principals=_registry_with_bob(),
    )
    # An unlisted client of a registered person is that person's agent.
    of_bob = authz.resolve_caller(access.context.http(("https://idp.example", "bob"), "app"))
    assert of_bob is not None
    assert of_bob.ctx.known and of_bob.ctx.active
    assert of_bob.ctx.person_id == "person:bob" and of_bob.ctx.person_known
    # A client of nobody the registry knows is an unknown principal, not a known agent.
    of_nobody = authz.resolve_caller(access.context.http(("https://idp.example", "zed"), "app"))
    assert of_nobody is not None
    assert not of_nobody.ctx.known and not of_nobody.ctx.active
    assert of_nobody.ctx.person_id is None
    assert not authz.check(
        access.context.http(("https://idp.example", "zed"), "app"), "put", MAIN
    ).allowed
    rows = _rows(tmp_path)
    assert rows[-1]["reason"] == "unknown-principal"
    # Bob holds no compile grant, so neither does his agent; anyone may read.
    bob_app = access.context.http(("https://idp.example", "bob"), "app")
    assert not authz.check(bob_app, "put", MAIN).allowed
    assert authz.check(bob_app, "read", MAIN).allowed


def test_a_policy_write_is_logged_on_the_resource_it_was_decided_on(tmp_path: Path) -> None:
    authz = access.authorizer(_config(policy=True), tmp_path, cache_dir=tmp_path / "cache")
    authz.check(access.context.cli(), "config.put", MAIN)
    rows = _rows(tmp_path)
    assert rows[-1]["right"] == "manage-policy" and rows[-1]["resource"] == "policy"


def test_the_owner_and_the_local_agent_hold_what_the_policy_grants(tmp_path: Path) -> None:
    store = _store(tmp_path, _config(policy=True))
    with acting_as(access.context.cli()):
        store.pages.put("a.md", b"x")
        assert store.pages.read("a.md") == b"x"
    with acting_as(access.context.stdio("Some Client")):
        store.pages.put("b.md", b"y")  # an agent of the owner, over a local channel
    with acting_as(access.context.http(("https://idp.example", "zed"), "app")):
        with pytest.raises(AccessDenied):  # an agent of nobody known
            store.pages.put("c.md", b"z")
    rows = _rows(tmp_path)
    granted = [r for r in rows if r["outcome"] == "granted" and r["right"] == "compile"]
    assert {r["channel"] for r in granted} == {"cli", "stdio"}
    assert all(r["policy_version"] for r in rows)


# -- the mapping ----------------------------------------------------------------


def test_each_operation_maps_to_the_right_the_issue_names() -> None:
    rights = authorization.OP_RIGHTS
    for op in ("get", "list", "recall", "history.read", "sync.fetch"):
        assert rights[op] is Right.READ
    for op in ("pages.put", "move", "history.commit", "sync.push"):
        assert rights[op] is Right.COMPILE
    assert rights["queue.answer"] is Right.APPROVE
    assert rights["config.put"] is Right.MANAGE_POLICY


def test_every_storage_operation_has_a_right() -> None:
    from athenaeum.storage.authz import OPERATIONS

    assert OPERATIONS <= set(authorization.OP_RIGHTS)


@pytest.mark.parametrize(
    ("name", "kind", "owner", "channel"),
    [
        ("cli", PrincipalKind.PERSON, True, Channel.CLI),
        ("hook", PrincipalKind.PERSON, True, Channel.CLI),
        ("hand-edit", PrincipalKind.PERSON, True, Channel.HAND_EDIT),
        ("scheduled", PrincipalKind.LIBRARIAN, True, Channel.SCHEDULED),
        ("unattributed", PrincipalKind.ANONYMOUS, False, Channel.CLI),
    ],
)
def test_system_callers_resolve_to_operator_librarian_or_anonymous(
    tmp_path: Path, name: str, kind: PrincipalKind, owner: bool, channel: Channel
) -> None:
    authz = access.authorizer(_config(policy=True), tmp_path, cache_dir=tmp_path / "cache")
    resolved = authz.resolve_caller(RequestContext.system(name))
    assert resolved is not None
    assert resolved.kind is kind
    assert resolved.ctx.is_owner is owner
    assert resolved.ctx.channel is channel
    if name in ("cli", "hook", "hand-edit"):
        assert resolved.ctx.principal_id == "person:ada"  # the policy's operator
    if name == "scheduled":
        assert resolved.ctx.principal_id == authorization.LIBRARIAN_ID


@pytest.mark.parametrize("policy", [True, False])
def test_an_unknown_system_name_is_refused(tmp_path: Path, policy: bool) -> None:
    store = _store(tmp_path, _config(policy=policy))
    calls = _spy(store)
    with acting_as(RequestContext.system("nobody")):
        with pytest.raises(AccessDenied) as caught:
            store.pages.read("a.md")
    assert "unknown system caller" in str(caught.value)
    assert calls == []
    rows = _rows(tmp_path)
    assert rows[-1]["reason"] == "unknown-principal" and rows[-1]["outcome"] == "denied"


def test_an_unknown_operation_is_refused(tmp_path: Path) -> None:
    authz = access.authorizer(_config(policy=False), tmp_path, cache_dir=tmp_path / "cache")
    assert not authz.check(access.context.cli(), "teleport", MAIN).allowed


# -- single-user installs keep every right, unchanged ------------------------------


CALLERS = [
    RequestContext.system("cli"),
    RequestContext.system("hook"),
    RequestContext.system("scheduled"),
    RequestContext.system("librarian"),
    RequestContext.system("serve"),
    RequestContext.system("unattributed"),
    RequestContext.system("nobody"),
    RequestContext(principal=("https://idp.example", "bob"), transport="mcp"),
    RequestContext(),
]


def test_a_single_user_install_answers_exactly_as_today(tmp_path: Path) -> None:
    config = _config(policy=False, vault=True)
    root = tmp_path / "knowledge"
    allow_bob = lambda caller, _loc: caller.principal == ("https://idp.example", "bob")  # noqa: E731
    today = DefaultAuthorizer(config, root, vault_read_allowed=allow_bob)
    authz = access.authorizer(
        config, root, vault_read_allowed=allow_bob, cache_dir=tmp_path / "cache"
    )
    assert authz.single_user
    from athenaeum.storage.authz import OPERATIONS

    for caller in CALLERS:
        for op in sorted(OPERATIONS):
            for location in (MAIN, "vault", "nowhere"):
                want = today.check(caller, op, location)
                got = authz.check(caller, op, location)
                assert got == want, (caller, op, location)


def test_a_single_user_install_logs_writes_and_vault_reads_but_not_page_reads(
    tmp_path: Path,
) -> None:
    # athenaeum#4171: this asserts a row per read, so ask for rows, not per-run counts.
    config = {**_config(policy=False, vault=True), "access_ledgers": {"own_reads": "rows"}}
    authz = access.authorizer(config, tmp_path, cache_dir=tmp_path / "cache")
    cli = access.context.cli()
    authz.check(cli, "read", MAIN)
    assert _rows(tmp_path) == []
    authz.check(cli, "put", MAIN)
    authz.check(cli, "read", "vault")
    rows = _rows(tmp_path)
    assert [(r["right"], r["resource"]) for r in rows] == [
        ("compile", f"loc:{MAIN}"),
        ("read", "loc:vault"),
    ]
    assert rows[0]["channel"] == "cli" and rows[0]["kind"] == "person"


def test_using_authorizer_sets_the_default_of_open_store(tmp_path: Path) -> None:
    config = _config(policy=False)
    assert current_authorizer_factory() is None
    with using_authorizer(access.authorizer):
        store = open_store(config, tmp_path / "k", create=True, cache_dir=tmp_path / "cache")
    assert isinstance(store._authorizer, authorization.AccessAuthorizer)
    plain = open_store(config, tmp_path / "k2", create=True, cache_dir=tmp_path / "cache")
    assert isinstance(plain._authorizer, DefaultAuthorizer)
    assert current_authorizer_factory() is None


# -- the context builders ---------------------------------------------------------


def test_an_http_context_is_an_agent_of_person_and_client() -> None:
    person = ("https://idp.example", "bob")
    ctx = access.context.http(person, "client 1", scopes=["read", "openid"], host="desk")
    assert ctx.principal == person and ctx.transport == "mcp"
    assert ctx.kind == "agent" and ctx.channel == "http"
    assert ctx.identity_key == ("https://idp.example", "bob", "client_1")
    assert ctx.on_behalf_of == "https://idp.example/bob"
    assert ctx.proof == IdentityProof.TOKEN_VERIFIED.value
    assert ctx.delegation_ceiling == ("read",)
    unverified = access.context.http(person, "client", verified=False)
    assert unverified.proof == IdentityProof.DECLARED.value
    anonymous = access.context.http(None, None)
    assert anonymous.kind == "anonymous" and anonymous.proof == "none"
    assert access.context.http(person, "c", scopes=["openid"]).delegation_ceiling is None


def test_a_stdio_context_is_an_agent_of_owner_and_client_name_with_declared_proof() -> None:
    ctx = access.context.stdio("My Client")
    assert ctx.kind == "agent" and ctx.channel == "stdio"
    assert ctx.identity_key == ("owner", "My_Client")
    assert ctx.proof == IdentityProof.DECLARED.value


def test_every_builder_sets_a_channel_and_a_kind() -> None:
    for name, build in access.context.BUILDERS.items():
        if name == "http":
            ctx = build(None, None)
        elif name == "stdio":
            ctx = build(None)
        else:
            ctx = build()
        assert ctx.channel in {c.value for c in Channel}, name
        assert ctx.kind in {k.value for k in PrincipalKind}, name
        assert ctx.proof in {p.value for p in IdentityProof}, name


def test_a_delegation_ceiling_narrows_an_agent(tmp_path: Path) -> None:
    config = _config(policy=True)
    authz = access.authorizer(config, tmp_path, cache_dir=tmp_path / "cache")
    ceiling = authz.check(
        RequestContext(
            kind="agent",
            identity_key=("owner", "x"),
            on_behalf_of="owner",
            channel="stdio",
            proof="declared",
            delegation_ceiling=("read",),
        ),
        "put",
        MAIN,
    )
    assert not ceiling.allowed and ceiling.reason == "delegation-ceiling"


# -- every entry point sets a context ---------------------------------------------


def _observed() -> dict[str, Any]:
    caller = current_caller()
    assert caller is not None
    return {"caller": caller, "factory": current_authorizer_factory()}


def test_the_cli_entry_point_sets_a_cli_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from athenaeum import cli

    seen: dict[str, Any] = {}

    def run(_args: Any) -> int:
        seen.update(_observed())
        return 0

    class _Parser:
        def parse_args(self, _argv: Any) -> argparse.Namespace:
            return argparse.Namespace(command="status", func=run)

    monkeypatch.setattr(cli, "_build_lazy_parser", lambda _command: _Parser())
    assert cli.main(["status"]) == 0
    caller = seen["caller"]
    assert caller.system_name == "cli" and caller.channel == "cli"
    assert caller.proof == "local-account"
    assert seen["factory"] is access.authorizer


def test_the_claude_code_hook_entry_point_sets_a_hook_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from athenaeum import claude_code_adapter

    seen: dict[str, Any] = {}

    def run(_argv: Any) -> int:
        seen.update(_observed())
        return 0

    monkeypatch.setattr(claude_code_adapter, "_run_hook", run)
    assert claude_code_adapter.main([]) == 0
    assert seen["caller"].system_name == "hook" and seen["caller"].channel == "cli"
    assert seen["factory"] is access.authorizer


def test_the_codex_entry_point_sets_a_hook_context() -> None:
    from athenaeum import codex_adapter

    seen: dict[str, Any] = {}

    @codex_adapter._as_hook
    def run() -> int:
        seen.update(_observed())
        return 0

    assert run() == 0
    assert seen["caller"].system_name == "hook" and seen["caller"].kind == "person"
    assert seen["factory"] is access.authorizer


def _server(tmp_path: Path) -> Any:
    from athenaeum.mcp_server import create_server

    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    (knowledge / "raw").mkdir()
    # The store is opened as an entry point opens one, inside ``authorizing()``: a store
    # handed to ``create_server`` is used as it is.
    with access.authorizing():
        store = facade_for(knowledge, {"storage": {"history": "none"}})
    server = create_server(
        store,
        cache_dir=tmp_path / "cache",
        config={"storage": {"history": "none"}},
    )
    seen: list[dict[str, Any]] = []

    @server.tool
    def probe_context() -> str:
        """Report the caller this tool call runs as."""
        seen.append(_observed())
        return "ok"

    return server, seen


def test_the_mcp_stdio_entry_point_sets_a_stdio_agent_context(tmp_path: Path) -> None:
    from fastmcp import Client

    server, seen = _server(tmp_path)

    async def go() -> None:
        async with Client(server) as client:
            await client.call_tool("probe_context", {})

    with acting_as(access.context.serve()):
        asyncio.run(go())
    caller = seen[0]["caller"]
    assert caller.channel == "stdio" and caller.kind == "agent"
    assert caller.identity_key is not None and caller.identity_key[0] == "owner"
    assert caller.proof == "declared" and caller.transport == "mcp"
    assert seen[0]["factory"] is access.authorizer


def test_the_mcp_server_store_uses_the_access_authorizer(tmp_path: Path) -> None:
    from athenaeum.storage.facade import _OPEN_FACADES

    before = set(map(id, list(_OPEN_FACADES)))
    _server(tmp_path)
    opened = [f for f in list(_OPEN_FACADES) if id(f) not in before]
    assert opened
    assert all(isinstance(f._authorizer, authorization.AccessAuthorizer) for f in opened)


def test_the_mcp_http_entry_point_sets_an_http_agent_context(
    tmp_path: Path, issuer: Any, _no_ambient_serve_auth_env: Any
) -> None:
    from tests.test_mcp_caller_authz_e2e import _World

    world = _World(tmp_path, issuer)
    seen: list[dict[str, Any]] = []

    @world.server.tool
    def probe_context() -> str:
        """Report the caller this tool call runs as."""
        seen.append(_observed())
        return "ok"

    world.run(issuer.mint(), "probe_context")
    caller = seen[0]["caller"]
    assert caller.channel == "http" and caller.kind == "agent"
    assert caller.proof == "token-verified" and caller.transport == "mcp"
    assert isinstance(caller.principal, tuple)
    assert caller.identity_key is not None and caller.identity_key[: len(caller.principal)] == (
        caller.principal
    )
    assert seen[0]["factory"] is access.authorizer
