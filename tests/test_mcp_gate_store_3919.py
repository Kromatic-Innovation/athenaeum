# SPDX-License-Identifier: Apache-2.0
"""The served sensitive-read gates, over a server built from the store (athenaeum#3919).

``create_server`` opens its own store with the per-caller vault predicate. These pin
what a caller gets from each tool that can return a sensitive value, whatever the
caller of ``create_server`` handed it: local, over HTTP with and without the vault
grant, with sensitive reads off and under ``--profile remote``, and the wiring of
``athenaeum serve`` itself.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.access.providers import request as ip
from athenaeum.cli import main
from athenaeum.remote_policy import build_remote_policy
from athenaeum.storage.facade import facade_for
from tests.store_support import callers_store
from tests.test_access_serve_policy import GRANTS, config_with, make_knowledge
from tests.test_mcp_oauth_resource_server import (
    ALLOWED_SUBJECT,
    ISSUER,
    RESOURCE,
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
    ALICE,
    ALL_VALUES,
    BOB,
    CONFIG,
    NOBODY,
    PERSON_VALUES,
    VENDOR_VALUES,
    _fresh_rights,
    seed_two_vaults,
)

_no_ambient_serve_auth_env = _env_fixture
issuer = _issuer_fixture
__all__ = ["_fresh_rights"]

HANDLE = PERSON_VALUES[0]
CONTACT_FIELD = "google_contact_sentinel"
CONTACT_VALUE = "zz-contact-field-sentinel-zz"


@pytest.fixture
def knowledge(tmp_path: Path) -> Path:
    root = seed_two_vaults(tmp_path / "knowledge")
    page = root / "wiki" / "alex.md"
    page.write_text(
        page.read_text(encoding="utf-8").replace(
            "type: person\n", f"type: person\n{CONTACT_FIELD}: {CONTACT_VALUE}\n", 1
        ),
        encoding="utf-8",
    )
    (root / "athenaeum.yaml").write_text(json.dumps(CONFIG), encoding="utf-8")
    return root


def _build(knowledge: Path, store: Any = None, **kwargs: Any) -> Any:
    from athenaeum.mcp_server import create_server

    return create_server(
        store if store is not None else callers_store(knowledge, CONFIG),
        cache_dir=knowledge.parent / "cache",
        config=CONFIG,
        **kwargs,
    )


def _fn(server: Any, name: str) -> Any:
    async def get() -> Any:
        return (await server.get_tool(name)).fn

    return asyncio.run(get())


def _call_all(call: Any) -> dict[str, str]:
    """Every sensitive read, through *call*; ``handle`` is the handle-query route."""
    return {
        "recall": call("recall", query="shared widgets", include_sensitive=True),
        "handle": call("recall", query=HANDLE, include_sensitive=True),
        "person": call("read_entity", uid="alex", entity_class="person", include_sensitive=True),
        "vendor": call("read_entity", uid="acme", entity_class="vendor", include_sensitive=True),
        "enumerate": call(
            "enumerate_entities",
            entity_type="person",
            fields=[CONTACT_FIELD],
            include_sensitive=True,
        ),
    }


def _local(server: Any) -> Any:
    def call(tool: str, **args: Any) -> str:
        out = _fn(server, tool)(**args)
        return out if isinstance(out, str) else json.dumps(out)

    return call


#: The principal of the request being served, or ``_FROM_THE_TOKEN``. ``create_server``
#: captures the resolver when it is built, so the patch is made before, and reads this at
#: call time.
_FROM_THE_TOKEN = object()
_PRINCIPAL: list[Any] = [_FROM_THE_TOKEN]


@pytest.fixture(autouse=True)
def _chosen_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    _PRINCIPAL[0] = _FROM_THE_TOKEN
    real = ip.request_principal

    def chosen(provider: Any, token: Any, *, config: Any = None) -> Any:
        if _PRINCIPAL[0] is _FROM_THE_TOKEN:
            return real(provider, token, config=config)
        return _PRINCIPAL[0]

    monkeypatch.setattr(ip, "request_principal", chosen)


class _Http:
    def __init__(self, server: Any, issuer: _FakeIssuer) -> None:
        self.issuer = issuer
        self.app = server.http_app(path="/mcp")

    def calls(self, principal: tuple[str, ...] | None) -> Any:
        _PRINCIPAL[0] = principal

        def call(tool: str, **args: Any) -> str:
            async def run() -> str:
                async with self.app.router.lifespan_context(self.app):
                    async with _mcp_client(self.app, self.issuer.mint()) as client:
                        result = await client.call_tool(tool, args, raise_on_error=False)
                        return str(result.content[0].text)

            return asyncio.run(run())

        return call


def _has(text: str, values: tuple[str, ...]) -> bool:
    return all(v in text for v in values)


def _none(text: str, values: tuple[str, ...]) -> bool:
    # the handle query echoes what the caller typed, so only the rest counts
    return not any(v in text for v in values if v != HANDLE)


def test_a_local_server_returns_every_value_to_the_flag(knowledge: Path) -> None:
    out = _call_all(_local(_build(knowledge)))
    assert _has(out["recall"], ALL_VALUES)
    assert _has(out["handle"], PERSON_VALUES)
    assert _has(out["person"], PERSON_VALUES)
    assert _has(out["vendor"], VENDOR_VALUES)
    assert CONTACT_VALUE in out["enumerate"]


@pytest.mark.parametrize(
    ("principal", "person", "vendor"),
    [(ALICE, True, False), (BOB, False, True), (NOBODY, False, False), (None, False, False)],
)
def test_http_values_follow_the_vault_grant(
    knowledge: Path,
    issuer: _FakeIssuer,
    principal: Any,
    person: bool,
    vendor: bool,
) -> None:
    server = _build(knowledge, serve_auth=_serve_auth(), jwks_http_client=issuer.http_client())
    out = _call_all(_Http(server, issuer).calls(principal))
    assert _has(out["person"], PERSON_VALUES) is person
    assert _has(out["vendor"], VENDOR_VALUES) is vendor
    assert _has(out["recall"], PERSON_VALUES) is person
    assert _has(out["recall"], VENDOR_VALUES) is vendor
    assert _has(out["handle"], PERSON_VALUES) is person
    # a refusal is an answer without the values, never a failed call
    assert "Alex Widget" in out["recall"] and "Acme Gadget" in out["recall"]
    assert json.loads(out["person"])["contact_included"] is person
    assert json.loads(out["vendor"])["contact_included"] is vendor
    if not person:
        assert _none(out["person"], PERSON_VALUES)
        assert _none(out["recall"], PERSON_VALUES)
        assert _none(out["handle"], PERSON_VALUES)
    if not vendor:
        assert _none(out["vendor"], VENDOR_VALUES)
        assert _none(out["recall"], VENDOR_VALUES)


def test_a_callers_store_that_refuses_a_vault_is_still_asked(
    knowledge: Path, issuer: _FakeIssuer
) -> None:
    """Every store open over the root is asked: one without a grant check refuses."""
    server = _build(
        knowledge,
        facade_for(knowledge, CONFIG),
        serve_auth=_serve_auth(),
        jwks_http_client=issuer.http_client(),
    )
    out = _call_all(_Http(server, issuer).calls(ALICE))
    for name in ("recall", "handle", "person", "vendor"):
        assert _none(out[name], ALL_VALUES), name


@pytest.mark.parametrize(
    "policy",
    [{"sensitive_reads": False}, {"profile": "remote"}],
    ids=["sensitive-reads-off", "profile-remote"],
)
def test_the_remote_pins_withhold_from_a_granted_caller(
    knowledge: Path,
    issuer: _FakeIssuer,
    policy: dict[str, Any],
) -> None:
    server = _build(
        knowledge,
        serve_auth=_serve_auth(),
        jwks_http_client=issuer.http_client(),
        remote_policy=build_remote_policy(**policy),
    )
    out = _call_all(_Http(server, issuer).calls(ALICE))
    for name in ("recall", "handle", "person", "vendor"):
        assert _none(out[name], ALL_VALUES), name
    assert CONTACT_VALUE not in out["enumerate"]


def _policy_config() -> dict[str, Any]:
    config = config_with(GRANTS)
    config["serve"] = {
        "auth": {
            "issuer": ISSUER,
            "resource": RESOURCE,
            "allowed_identities": [ALLOWED_SUBJECT],
            "jwks_uri": _serve_auth().jwks_uri,
        }
    }
    return config


def _served_by_the_command(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], **extra: Any
) -> Any:
    """``athenaeum serve`` run for real up to ``server.run``; returns the built server."""
    import athenaeum.mcp_server as mcp_mod

    real = mcp_mod.create_server
    built: list[Any] = []

    class _Stopped:
        def run(self, *args: object, **kwargs: object) -> None:
            raise KeyboardInterrupt

    def record(*args: Any, **kwargs: Any) -> Any:
        built.append(real(*args, **kwargs, **extra))
        return _Stopped()

    monkeypatch.setattr(mcp_mod, "create_server", record)
    assert main(argv) == 0
    return built[0]


def test_serve_wires_the_policy_the_auth_and_the_audit_log(
    tmp_path: Path, issuer: _FakeIssuer, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_knowledge(tmp_path)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(_policy_config()), encoding="utf-8")
    audit = tmp_path / "audit.jsonl"
    server = _served_by_the_command(
        monkeypatch,
        [
            "serve",
            "--path",
            str(root),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--transport",
            "http",
            "--audit-log",
            str(audit),
        ],
        jwks_http_client=issuer.http_client(),
    )
    app = server.http_app(path="/mcp")

    async def run(token: str, tool: str, **args: Any) -> str:
        async with app.router.lifespan_context(app):
            async with _mcp_client(app, token) as client:
                result = await client.call_tool(tool, args, raise_on_error=False)
                return str(result.content[0].text)

    # the one registry person may read the page under the policy
    assert "Open Widget" in asyncio.run(run(issuer.mint(), "recall", query="widget"))
    reader = issuer.mint(scope="athenaeum.read")
    refused = asyncio.run(run(reader, "remember", content="a note"))
    assert refused == "athenaeum: not-permitted"
    assert not list((root / "raw").rglob("*.md"))
    assert "recall" in audit.read_text(encoding="utf-8")


def test_serve_over_http_under_the_remote_profile_needs_a_policy(
    knowledge: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["serve", "--path", str(knowledge), "--transport", "http", "--profile", "remote"]
    assert main(argv) == 1
    assert (
        "refusing to serve --profile remote over HTTP with no access: policy"
        in capsys.readouterr().err
    )


def test_serve_sensitive_reads_off_withholds(
    knowledge: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _served_by_the_command(
        monkeypatch,
        [
            "serve",
            "--path",
            str(knowledge),
            "--cache-dir",
            str(knowledge.parent / "cache"),
            "--sensitive-reads",
            "off",
        ],
    )
    out = _call_all(_local(server))
    for name in ("recall", "handle", "person", "vendor"):
        assert _none(out[name], ALL_VALUES), name
    assert CONTACT_VALUE not in out["enumerate"]


@pytest.mark.parametrize(
    ("yaml_text", "env"),
    [
        ("storage:\n  history: nonsense\n", None),
        ("storage:\n  adapters:\n    x:\n      backing_store: nope\n", None),
        ("", ("KNOWLEDGE_WIKI_PATH", "outside")),
        ("", ("KNOWLEDGE_RAW_PATH", "knowledge/raw/sub")),
    ],
    ids=["history", "adapter", "wiki-outside", "raw-below"],
)
def test_serve_refuses_what_its_store_cannot_be(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    yaml_text: str,
    env: tuple[str, str] | None,
) -> None:
    import athenaeum.mcp_server as mcp_mod

    root = tmp_path / "knowledge"
    for folder in (root / "wiki", root / "raw" / "sub", tmp_path / "outside"):
        folder.mkdir(parents=True)
    (root / "athenaeum.yaml").write_text(yaml_text, encoding="utf-8")
    if env is not None:
        monkeypatch.setenv(env[0], str(tmp_path / env[1]))
    built: list[Any] = []
    monkeypatch.setattr(mcp_mod, "create_server", lambda *a, **k: built.append(a))

    assert main(["serve", "--path", str(root), "--cache-dir", str(tmp_path / "cache")]) == 1

    captured = capsys.readouterr()
    assert "[storage] cannot serve" in captured.err
    assert captured.out == ""
    assert built == []


def test_serve_still_takes_a_linked_raw_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (tmp_path / "raw-elsewhere").mkdir()
    (root / "raw").symlink_to(tmp_path / "raw-elsewhere")
    server = _served_by_the_command(
        monkeypatch, ["serve", "--path", str(root), "--cache-dir", str(tmp_path / "cache")]
    )
    assert server is not None
