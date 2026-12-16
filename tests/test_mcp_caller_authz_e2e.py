# SPDX-License-Identifier: Apache-2.0
"""A served tool call under serve auth reaches the facade as the token's principal (athenaeum#3449).

A real FastMCP client sends a real signed token to ``create_server`` over the
in-process transport. A probe tool registered on that server asks the storage
facade (built with the per-caller vault predicate) what the caller may do, and a
middleware does the same for a non-tool path (``list_tools``).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.access.providers import request as ip
from athenaeum.models import asserter_identity_key
from athenaeum.request_context import Caller, acting_as, current_caller
from athenaeum.serve_auth import verified_asserter
from athenaeum.storage import local
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.backend import Key
from athenaeum.storage.facade import open_store
from athenaeum.vault_grant import caller_vault_read_check
from tests.test_mcp_oauth_resource_server import (
    ALLOWED_SUBJECT,
    ISSUER,
    STRANGER_SUBJECT,
    _FakeIssuer,
    _mcp_client,
    _serve_auth,
)
from tests.test_mcp_oauth_resource_server import (
    _no_ambient_serve_auth_env as _env_fixture,
)
from tests.test_mcp_oauth_resource_server import (
    issuer as _issuer_fixture,
)

_no_ambient_serve_auth_env = _env_fixture
issuer = _issuer_fixture

OFF = {"embedded": False, "recallable": False, "merge_eligible": False}
CONFIG: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {
            "vault": {
                "backend": "memory",
                "surface_root": "vault",
                "sensitive": True,
                "corpus_policy": OFF,
            }
        },
        "mapping": {"secret": "vault"},
    }
}


def _expected_principal(issuer: _FakeIssuer, **claims: Any) -> tuple[str, ...]:
    """The principal the token's own claims name, derived without the server."""
    payload = {"iss": ISSUER, "sub": ALLOWED_SUBJECT, **claims}
    return tuple(asserter_identity_key(verified_asserter(payload)))


class _World:
    def __init__(self, tmp_path: Path, issuer: _FakeIssuer) -> None:
        from athenaeum.mcp_server import create_server

        local._reset_store_locations()
        self.issuer = issuer
        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)
        (knowledge / "raw").mkdir()
        (knowledge / "vault" / "_store").mkdir(parents=True)
        (knowledge / "vault" / "_store" / "access.yaml").write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "store_id": "st_q7m2xk4vwz5d",
                    "roles": {
                        "reader": {
                            "rights": ["read"],
                            "members": [{"iss": ISSUER, "sub": ALLOWED_SUBJECT}],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.audit = tmp_path / "audit.jsonl"
        self.cache = tmp_path / "cache"
        self.store = open_store(
            CONFIG,
            knowledge,
            create=True,
            cache_dir=tmp_path / "cache",
            vault_read_allowed=caller_vault_read_check(
                enforce=True,
                config=CONFIG,
                knowledge_root=knowledge,
            ),
        )
        # Seeded under the backend: the vault's declaration grants this install no compile.
        self.store._locations["vault"].backend.put(Key("pages", "s.md"), b"the secret")
        self.listed: list[dict[str, Any]] = []
        self.server = create_server(
            raw_root=knowledge / "raw",
            wiki_root=knowledge / "wiki",
            cache_dir=tmp_path / "cache",
            config=CONFIG,
            serve_auth=_serve_auth(
                allowed_identities=frozenset({ALLOWED_SUBJECT, STRANGER_SUBJECT})
            ),
            jwks_http_client=issuer.http_client(),
            audit_log_path=self.audit,
        )
        self._add_probe()
        self._add_list_recorder()
        self.app = self.server.http_app(path="/mcp")

    def _observe(self) -> dict[str, Any]:
        caller = current_caller()
        try:
            self.store.pages.read("s.md", page_type="secret")
            vault = "allowed"
        except AccessDenied:
            vault = "denied"
        return {
            "principal": (
                list(caller.principal)
                if caller and isinstance(caller.principal, tuple)
                else (caller.principal if caller else None)
            ),
            "system": caller.system_name if caller else None,
            "transport": caller.transport if caller else None,
            "vault": vault,
        }

    def _add_probe(self) -> None:
        world = self

        @self.server.tool
        def probe_caller() -> str:
            """Report who the storage facade believes is calling."""
            return json.dumps(world._observe())

    def _add_list_recorder(self) -> None:
        from fastmcp.server.middleware import Middleware

        world = self

        class _Recorder(Middleware):
            async def on_list_tools(self, context: Any, call_next: Any) -> Any:
                world.listed.append(world._observe())
                return await call_next(context)

        self.server.add_middleware(_Recorder())

    def run(self, token: str, tool: str | None = None, **args: Any) -> Any:
        async def go() -> Any:
            async with self.app.router.lifespan_context(self.app):
                async with _mcp_client(self.app, token) as client:
                    if tool is None:
                        return await client.list_tools()
                    result = await client.call_tool(tool, args)
                    return str(result.content[0].text)

        # What `athenaeum serve` does around the server loop (cli.main).
        with acting_as(Caller.system("serve")):
            return asyncio.run(go())


@pytest.fixture
def world(tmp_path: Path, issuer: _FakeIssuer) -> Any:
    yield _World(tmp_path, issuer)
    local._reset_store_locations()


def test_a_served_tool_call_reaches_the_facade_as_the_tokens_principal(world: _World) -> None:
    token = world.issuer.mint()
    seen = json.loads(world.run(token, "probe_caller"))
    expected = _expected_principal(world.issuer)
    assert expected and ALLOWED_SUBJECT in "".join(expected)
    assert seen["principal"] == list(expected)  # the token's principal, nothing else
    assert seen["transport"] == "mcp" and seen["system"] is None
    assert seen["vault"] == "allowed"  # it holds the read grant on the vault


def test_another_token_on_the_same_facade_gets_its_own_answer(world: _World) -> None:
    granted = json.loads(world.run(world.issuer.mint(), "probe_caller"))
    stranger_token = world.issuer.mint(sub=STRANGER_SUBJECT)
    stranger = json.loads(world.run(stranger_token, "probe_caller"))
    again = json.loads(world.run(world.issuer.mint(), "probe_caller"))
    assert stranger["principal"] == list(_expected_principal(world.issuer, sub=STRANGER_SUBJECT))
    assert stranger["principal"] != granted["principal"]
    assert [granted["vault"], stranger["vault"], again["vault"]] == [
        "allowed",
        "denied",
        "allowed",
    ]
    rows = local.ledger("access_audit", cache_dir=world.cache).read()
    outcomes = [
        r["outcome"]
        for r in rows
        if r["op"] == "read"
        and r["location"] == "vault"
        and not r["principal"].startswith("system:")
    ]
    assert outcomes == ["granted", "denied", "granted"]  # one audited decision per request


def test_a_non_tool_path_runs_as_the_serve_process_not_the_owner(world: _World) -> None:
    world.run(world.issuer.mint())  # list_tools: no tool, no per-request principal
    assert world.listed, "the list_tools middleware ran"
    seen = world.listed[-1]
    assert seen["system"] == "serve" and seen["transport"] == "system"
    assert seen["vault"] == "denied"  # least privilege: never the install's owner


def test_a_raising_identity_provider_fails_only_calls_that_need_a_principal(
    tmp_path: Path,
    issuer: _FakeIssuer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def boom(provider: Any, access_token: Any, *, config: Any = None) -> Any:
        raise RuntimeError("identity provider is down")

    monkeypatch.setattr(ip, "request_principal", boom)
    world = _World(tmp_path, issuer)
    try:
        token = world.issuer.mint()
        # a call that needs no principal still works, as an anonymous caller ...
        seen = json.loads(world.run(token, "probe_caller"))
        assert seen["principal"] is None and seen["vault"] == "denied"
        world.run(token, "recall", query="anything")
        # ... and the call that needs one fails with the provider's own error
        with pytest.raises(ExceptionGroup):  # the client's task group re-raises the MCP error
            world.run(token, "recall", query="anything", include_sensitive=True)
        assert "identity provider is down" in caplog.text  # the provider's own error
    finally:
        local._reset_store_locations()
