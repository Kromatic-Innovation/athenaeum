# SPDX-License-Identifier: Apache-2.0
"""A running ``athenaeum serve`` returns vault values to who may read them (athenaeum#4276).

Every call here is made from inside ``server.run``, so every store the command opened
is still open: each of them is asked about a vault read.
"""

from __future__ import annotations

import asyncio
import functools
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import storage
from athenaeum.cli import main
from tests.test_access_serve_policy import (
    GRANTS,
    PRINCIPALS,
    SERVICE_SUBJECT,
    config_with,
)
from tests.test_mcp_oauth_resource_server import (
    ALLOWED_SUBJECT,
    ISSUER,
    RESOURCE,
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
from tests.test_vault_read_grant import (
    CONFIG,
    PERSON_VALUES,
    _fresh_rights,
    seed_two_vaults,
)

_no_ambient_serve_auth_env = _env_fixture
issuer = _issuer_fixture
__all__ = ["_fresh_rights"]

#: A second registry person, with ``read`` on the pages and no grant on the vault.
OTHER_SUBJECT = STRANGER_SUBJECT
UNKNOWN_SUBJECT = "nobody|unregistered"


def _config() -> dict[str, Any]:
    grants = json.loads(json.dumps(GRANTS))
    grants += [
        {"to": "person:other", "rights": ["read"], "on": "main"},
        {"to": "person:remote", "rights": ["read"], "on": "va"},
        {"to": "owner", "rights": ["read"], "on": "va"},
    ]
    config = config_with(grants)
    config["storage"] = {**CONFIG["storage"], "history": "none"}
    config["access"]["stores"]["va"] = {"location": "vault_a"}
    config["serve"] = {
        "auth": {
            "issuer": ISSUER,
            "resource": RESOURCE,
            "allowed_identities": [
                ALLOWED_SUBJECT,
                OTHER_SUBJECT,
                SERVICE_SUBJECT,
                UNKNOWN_SUBJECT,
            ],
            "jwks_uri": _serve_auth().jwks_uri,
        }
    }
    return config


@pytest.fixture
def knowledge(tmp_path: Path) -> Path:
    root = seed_two_vaults(tmp_path / "knowledge")
    declaration = {
        "version": 1,
        "store_id": "st_q7m2xk4vwz5d",
        "roles": {
            "reader": {"rights": ["read"], "members": [{"iss": ISSUER, "sub": ALLOWED_SUBJECT}]}
        },
    }
    (root / "vault_a" / "_store" / "access.yaml").write_text(
        yaml.safe_dump(declaration), encoding="utf-8"
    )
    principals = json.loads(json.dumps(PRINCIPALS))
    principals["people"].append(
        {"id": "other", "label": "Other", "identities": [{"iss": ISSUER, "sub": OTHER_SUBJECT}]}
    )
    (root / "principals.yaml").write_text(yaml.safe_dump(principals), encoding="utf-8")
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(_config()), encoding="utf-8")
    return root


def _serve_and_call(
    monkeypatch: pytest.MonkeyPatch,
    knowledge: Path,
    calls: Any,
    *extra: str,
    **build: Any,
) -> Any:
    """``athenaeum serve``; *calls(server)* runs in place of ``server.run``."""
    import athenaeum.mcp_server as mcp_mod

    real = mcp_mod.create_server
    seen: list[Any] = []

    def built(**kwargs: Any) -> Any:
        server = real(**kwargs, **build)

        def run(*_args: object, **_kwargs: object) -> None:
            seen.append(calls(server))
            raise KeyboardInterrupt

        server.run = run
        return server

    monkeypatch.setattr(mcp_mod, "create_server", built)
    cache = str(knowledge.parent / "cache")
    assert main(["serve", "--path", str(knowledge), "--cache-dir", cache, *extra]) == 0
    (result,) = seen
    return result


def _read(client: Any) -> Any:
    return client.call_tool(
        "read_entity",
        {"uid": "alex", "entity_class": "person", "include_sensitive": True},
        raise_on_error=False,
    )


def _text(result: Any) -> str:
    return "".join(getattr(c, "text", "") for c in result.content)


def _over_http(server: Any, issuer: _FakeIssuer, subject: str) -> str:
    app = server.http_app(path="/mcp")

    async def go() -> str:
        async with app.router.lifespan_context(app):
            async with _mcp_client(app, issuer.mint(sub=subject)) as client:
                return _text(await _read(client))

    return asyncio.run(go())


def _local(server: Any) -> str:
    from fastmcp import Client

    async def go() -> str:
        async with Client(server) as client:
            return _text(await _read(client))

    return asyncio.run(go())


def _got_values(text: str) -> bool:
    return all(value in text for value in PERSON_VALUES)


def _no_values(text: str) -> bool:
    return not any(value in text for value in PERSON_VALUES)


def test_the_local_owner_reads_a_vault_value(
    knowledge: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _serve_and_call(monkeypatch, knowledge, _local)
    assert _got_values(out), out


@pytest.mark.parametrize(
    ("subject", "granted"),
    [
        (ALLOWED_SUBJECT, True),
        (OTHER_SUBJECT, False),
        (SERVICE_SUBJECT, False),
        (UNKNOWN_SUBJECT, False),
    ],
    ids=["person-with-grant", "person-without", "service", "unknown"],
)
def test_over_http_only_the_person_with_the_grant_reads_it(
    knowledge: Path,
    issuer: _FakeIssuer,
    monkeypatch: pytest.MonkeyPatch,
    subject: str,
    granted: bool,
) -> None:
    out = _serve_and_call(
        monkeypatch,
        knowledge,
        functools.partial(_over_http, issuer=issuer, subject=subject),
        "--transport",
        "http",
        jwks_http_client=issuer.http_client(),
    )
    assert (_got_values(out) if granted else _no_values(out)), out
    if subject in (ALLOWED_SUBJECT, OTHER_SUBJECT, SERVICE_SUBJECT):
        # an answered read with the values withheld, not a failed call
        assert json.loads(out)["contact_included"] is granted


@pytest.mark.parametrize(
    "pin", [("--sensitive-reads", "off"), ("--profile", "remote")], ids=["reads-off", "remote"]
)
def test_the_pins_still_withhold_from_the_person_with_the_grant(
    knowledge: Path,
    issuer: _FakeIssuer,
    monkeypatch: pytest.MonkeyPatch,
    pin: tuple[str, str],
) -> None:
    out = _serve_and_call(
        monkeypatch,
        knowledge,
        functools.partial(_over_http, issuer=issuer, subject=ALLOWED_SUBJECT),
        "--transport",
        "http",
        *pin,
        jwks_http_client=issuer.http_client(),
    )
    assert _no_values(out), out
    assert json.loads(out)["contact_included"] is False


def test_the_store_the_command_hands_over_checks_the_caller(
    knowledge: Path, issuer: _FakeIssuer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``remember`` uses that store, so it must not allow a vault read to everybody."""
    import athenaeum.mcp_server as mcp_mod
    from athenaeum.request_context import RequestContext

    real = mcp_mod.create_server
    answers: list[bool] = []

    def built(**kwargs: Any) -> Any:
        server = real(**kwargs, jwks_http_client=issuer.http_client())

        def run(*_args: object, **_kwargs: object) -> None:
            for subject in (ALLOWED_SUBJECT, OTHER_SUBJECT):
                caller = RequestContext(principal=(ISSUER, subject), transport="mcp")
                with storage.acting_as(caller):
                    answers.append(kwargs["store"].vault.read_check()("vault_a"))
            raise KeyboardInterrupt

        server.run = run
        return server

    monkeypatch.setattr(mcp_mod, "create_server", built)
    cache = str(knowledge.parent / "cache")
    argv = ["serve", "--path", str(knowledge), "--cache-dir", cache, "--transport", "http"]
    assert main(argv) == 0
    assert answers == [True, False]
