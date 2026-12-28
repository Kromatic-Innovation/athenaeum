# SPDX-License-Identifier: Apache-2.0
"""A server under an ``access:`` policy that grants ``anyone`` nothing.

One world for the served surface: a store with one page, a policy whose grants
name the owner, one registry person and one registry service, and a fake issuer.
A real FastMCP client sends real signed tokens over the in-process transport.
"""

from __future__ import annotations

import asyncio
import functools
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import access
from athenaeum.request_context import acting_as
from athenaeum.storage import local
from athenaeum.storage.facade import facade_for
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
from tests.store_support import root_store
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

MAIN = DEFAULT_ADAPTER_NAME
SERVICE_SUBJECT = "svc|release-bot"
ALL_RIGHTS = [
    "read", "propose", "write", "compile", "approve",
    "manage-policy", "manage-identities", "erase", "break-glass",
]  # fmt: skip

#: Nothing is granted to ``anyone`` or ``everyone``.
GRANTS: list[dict[str, Any]] = [
    {"to": "owner", "rights": ALL_RIGHTS, "on": "main"},
    {"to": "person:remote", "rights": ["read"], "on": "main"},
    {"to": "service:bot", "rights": ["read", "write"], "on": "main"},
]

#: The registry, written the way the principals file documents it: bare ids.
PRINCIPALS: dict[str, Any] = {
    "version": 2,
    "people": [
        {"id": "remote", "label": "Remote", "identities": [{"iss": ISSUER, "sub": ALLOWED_SUBJECT}]}
    ],
    "services": [
        {
            "id": "bot",
            "label": "Bot",
            "owner": "remote",
            "identities": [{"iss": ISSUER, "sub": SERVICE_SUBJECT}],
        }
    ],
}


def config_with(grants: list[dict[str, Any]] | None, operator: str | None = None) -> dict[str, Any]:
    """A store config; *grants* ``None`` is an install with no ``access:`` block."""
    config: dict[str, Any] = {"storage": {"history": "none"}, "search_backend": "keyword"}
    if grants is not None:
        config["access"] = {
            "version": 2,
            "contact_details": "readable",
            "stores": {"main": {"location": MAIN}},
            "grants": json.loads(json.dumps(grants)),
        }
        if operator is not None:
            config["access"]["operator"] = operator
    return config


def make_knowledge(tmp_path: Path, principals: dict[str, Any] | None = PRINCIPALS) -> Path:
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    (knowledge / "raw").mkdir()
    (knowledge / "wiki" / "open-widget.md").write_text(
        "---\nname: Open Widget\nuid: openwidget1\ntype: reference\naccess: open\n"
        "description: A widget anybody may read\n---\n\nThe open widget record.\n",
        encoding="utf-8",
    )
    if principals is not None:
        (knowledge / "principals.yaml").write_text(yaml.safe_dump(principals), encoding="utf-8")
    return knowledge


class World:
    """A served store. ``http=False`` builds the local (stdio) server instead."""

    def __init__(
        self,
        tmp_path: Path,
        issuer: _FakeIssuer | None,
        *,
        grants: list[dict[str, Any]] | None = GRANTS,
        http: bool = True,
        principals: dict[str, Any] | None = PRINCIPALS,
        operator: str | None = None,
    ) -> None:
        from athenaeum.mcp_server import create_server

        local._reset_store_locations()
        self.issuer = issuer
        self.config = config_with(grants, operator)
        self.knowledge = make_knowledge(tmp_path, principals)
        self.cache = tmp_path / "cache"
        kwargs: dict[str, Any] = {}
        if http:
            assert issuer is not None
            kwargs = {
                "transport": "http",
                "serve_auth": _serve_auth(
                    allowed_identities=frozenset(
                        {ALLOWED_SUBJECT, STRANGER_SUBJECT, SERVICE_SUBJECT}
                    )
                ),
                "jwks_http_client": issuer.http_client(),
            }
        # What ``athenaeum serve`` does around building and running the server (cli.main).
        with acting_as(access.context.serve()), access.authorizing():
            self.store = facade_for(self.knowledge, self.config)
            self.server = create_server(
                self.store, cache_dir=self.cache, config=self.config, **kwargs
            )
            self.app = self.server.http_app(path="/mcp") if http else None

    def call(self, sub: str | None, tool: str | None = None, **args: Any) -> Any:
        """Call *tool* as the token subject *sub* (``None``: list the tools)."""
        assert self.issuer is not None and self.app is not None
        token = self.issuer.mint(sub=sub)

        async def go() -> Any:
            async with self.app.router.lifespan_context(self.app):
                async with _mcp_client(self.app, token) as client:
                    if tool is None:
                        return {t.name for t in await client.list_tools()}
                    result = await client.call_tool(tool, args, raise_on_error=False)
                    text = "".join(getattr(c, "text", "") for c in result.content)
                    return result.is_error, text

        with acting_as(access.context.serve()):
            return asyncio.run(go())

    def call_local(self, tool: str, **args: Any) -> Any:
        """Call *tool* over the in-process (stdio-shaped) transport."""
        from fastmcp import Client

        async def go() -> Any:
            async with Client(self.server) as client:
                result = await client.call_tool(tool, args, raise_on_error=False)
                return result.is_error, "".join(getattr(c, "text", "") for c in result.content)

        with acting_as(access.context.serve()):
            return asyncio.run(go())

    def rows(self) -> list[dict[str, Any]]:
        led = local.ledger("access_decision_log", cache_dir=self.cache, key="main")
        return list(led.iter_reversed())[::-1]

    def raw_text(self) -> str:
        return "".join(
            p.read_text(errors="ignore") for p in (self.knowledge / "raw").rglob("*") if p.is_file()
        )


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    local._reset_store_locations()
    yield
    local._reset_store_locations()


# -- start-up ------------------------------------------------------------------------


def test_a_local_server_starts_under_a_policy_that_grants_anyone_nothing(tmp_path: Path) -> None:
    world = World(tmp_path, None, http=False)
    error, text = world.call_local("recall", query="widget")
    assert not error and "Open Widget" in text


def test_an_http_server_starts_and_still_refuses_an_unlisted_caller(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = World(tmp_path, issuer)
    error, text = world.call(STRANGER_SUBJECT, "recall", query="widget")
    assert "Open Widget" not in text and "open widget record" not in text
    assert error and "not-permitted" in text


# -- a registry person or service named by a grant ------------------------------------


def test_a_person_grant_is_honoured_for_the_token_the_registry_maps_to_it(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = World(tmp_path, issuer)
    error, text = world.call(ALLOWED_SUBJECT, "recall", query="widget")
    assert not error and "Open Widget" in text
    granted = [r for r in world.rows() if r["outcome"] == "granted" and r["channel"] == "http"]
    assert granted and granted[-1]["grant"].endswith("person:remote")


def test_a_service_grant_is_honoured_for_the_token_the_registry_maps_to_it(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = World(tmp_path, issuer)
    error, text = world.call(SERVICE_SUBJECT, "recall", query="widget")
    assert not error and "Open Widget" in text


# -- remember needs ``write`` ---------------------------------------------------------


def test_a_caller_granted_write_is_shown_remember_and_its_call_works(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = World(tmp_path, issuer)
    assert "remember" in world.call(SERVICE_SUBJECT)
    error, text = world.call(SERVICE_SUBJECT, "remember", content="the zephyr fact", source="t")
    assert not error, text
    assert "the zephyr fact" in world.raw_text()


def test_a_caller_without_write_is_not_shown_remember_and_its_call_is_denied(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = World(tmp_path, issuer)
    assert "remember" not in world.call(ALLOWED_SUBJECT)
    error, text = world.call(ALLOWED_SUBJECT, "remember", content="the zephyr fact", source="t")
    assert error and "not-permitted" in text
    assert "the zephyr fact" not in world.raw_text()


# -- a refused read is not an empty result --------------------------------------------

#: A policy under which even the owner may not read the store.
NO_READ: list[dict[str, Any]] = [{"to": "owner", "rights": ["compile"], "on": "main"}]


def test_a_remote_caller_refused_the_store_is_told_not_permitted_and_nothing_more(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = World(tmp_path, issuer)
    error, text = world.call(STRANGER_SUBJECT, "recall", query="widget")
    assert error and "not-permitted" in text
    for leak in ("unknown-principal", "no-grant", "wiki-markdown", "No wiki pages matched"):
        assert leak not in text


def test_a_search_the_caller_may_run_still_answers_no_match_quietly(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = World(tmp_path, issuer)
    error, text = world.call(ALLOWED_SUBJECT, "recall", query="xylophone-nothing")
    assert not error and "No wiki pages matched" in text


def test_a_local_caller_refused_the_store_is_told_the_reason(tmp_path: Path) -> None:
    world = World(tmp_path, None, http=False, grants=NO_READ)
    error, text = world.call_local("recall", query="widget")
    assert error and "the read was refused" in text and "access: block" in text
    assert "No wiki pages matched" not in text


def _cli_recall(
    tmp_path: Path, grants: list[dict[str, Any]], query: str, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    from athenaeum.cli import main

    knowledge = make_knowledge(tmp_path)
    (knowledge / "athenaeum.yaml").write_text(yaml.safe_dump(config_with(grants)), encoding="utf-8")
    code = main(["recall", query, "--path", str(knowledge), "--cache-dir", str(tmp_path / "cache")])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_the_command_line_recall_exits_non_zero_when_the_read_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _cli_recall(tmp_path, NO_READ, "widget", capsys)
    assert code != 0 and out == ""
    assert "the read was refused" in err and "No results" not in err


def test_the_command_line_recall_still_reports_no_results_when_nothing_matches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _out, err = _cli_recall(tmp_path, GRANTS, "xylophone-nothing", capsys)
    assert code == 0 and "No results" in err


def test_the_refusal_names_the_log_when_the_log_is_why() -> None:
    from athenaeum.recall_service import read_refused_message

    text = read_refused_message("audit-unwritable", local=True)
    assert "athenaeum access log verify" in text
    assert read_refused_message("audit-unwritable", local=False) == "athenaeum: not-permitted"


# -- the matrix: who may do what, before and after -------------------------------------

OFF = {"embedded": False, "recallable": False, "merge_eligible": False}
CALLERS = ("owner", "person", "service", "unmapped", "anonymous")
OPS = ("read-main", "read-vault", "write", "remember", "compile", "new-page")


def _matrix_config(policy: bool) -> dict[str, Any]:
    config = config_with(None)
    config["storage"]["adapters"] = {
        "vault": {
            "backend": "memory",
            "surface_root": "vault",
            "sensitive": True,
            "corpus_policy": dict(OFF),
        }
    }
    if policy:
        config["access"] = {
            "version": 2,
            "contact_details": "readable",
            "stores": {"main": {"location": MAIN}, "vault": {"location": "vault"}},
            "grants": [
                {"to": "owner", "rights": ALL_RIGHTS, "on": ["main", "vault"]},
                {"to": "person:remote", "rights": ["read"], "on": "main"},
                {"to": "service:bot", "rights": ["read", "write"], "on": "main"},
            ],
        }
    return config


def _matrix_callers() -> dict[str, Any]:
    return {
        "owner": access.context.cli(),
        "person": access.context.http((ISSUER, ALLOWED_SUBJECT), "client"),
        "service": access.context.http((ISSUER, SERVICE_SUBJECT), "client"),
        "unmapped": access.context.http((ISSUER, STRANGER_SUBJECT), "client"),
        "anonymous": access.context.http(None, None, verified=False),
    }


def matrix(tmp_path: Path, *, policy: bool, broken_log: bool = False) -> dict[str, str]:
    """``"<caller> <op>" -> "allow" | "deny"`` for every cell, asked of a live store.

    The store is opened as a server opens it, and the registry is the documented
    YAML file with bare ids. ``write`` changes a raw item that exists, ``remember``
    creates a new one, ``compile`` puts a page, ``new-page`` creates one.
    """
    from athenaeum.access import authorization
    from athenaeum.access.audit import AuditUnwritable
    from athenaeum.storage.authz import AccessDenied
    from athenaeum.storage.facade import open_store

    local._reset_store_locations()
    config = _matrix_config(policy)
    knowledge = make_knowledge(tmp_path)
    with acting_as(access.context.cli()), access.authorizing():
        store = open_store(config, knowledge, create=True, cache_dir=tmp_path / "cache")
        preload = getattr(
            access.authorizer(config, knowledge, cache_dir=tmp_path / "cache"),
            "preload_principals",
            None,
        )
        if preload is not None:
            preload()
        store.pages.put("p.md", b"---\nname: P\n---\n\nbody\n")
        store.raw.put("s/seed.md", b"seed")
    real = authorization.log_decision

    def unwritable(**_fields: Any) -> Any:
        raise AuditUnwritable("the access decision log is unwritable: test")

    probes = {
        "read-main": lambda n: store.pages.read("p.md"),
        "read-vault": lambda n: store._gate(store._caller(), "read", ["vault"]),
        "write": lambda n: store.raw.put("s/seed.md", b"changed"),
        "remember": lambda n: store.raw.put(f"s/new-{n}.md", b"new", expect=None),
        "compile": lambda n: store.pages.put(f"c-{n}.md", b"---\nname: C\n---\n\nbody\n"),
        # A put that must create its object, like new intake, but a page: never ``write``.
        "new-page": lambda n: store.pages.put(f"n-{n}.md", b"---\nname: N\n---\n", expect=None),
    }
    cells: dict[str, str] = {}
    if broken_log:
        authorization.log_decision = unwritable  # type: ignore[assignment]
    try:
        for who, caller in _matrix_callers().items():
            for op, probe in probes.items():
                with acting_as(caller):
                    try:
                        probe(who)
                        cells[f"{who} {op}"] = "allow"
                    except AccessDenied:
                        cells[f"{who} {op}"] = "deny"
    finally:
        authorization.log_decision = real  # type: ignore[assignment]
    return cells


def _table(allowed: dict[str, tuple[str, ...]]) -> dict[str, str]:
    return {
        f"{who} {op}": "allow" if op in allowed.get(who, ()) else "deny"
        for who in CALLERS
        for op in OPS
    }


#: An install with no ``access:`` block, on the base branch and now. Measured on
#: the base branch with this same function.
NO_POLICY = _table(
    {
        "owner": OPS,
        **{who: ("read-main", "write", "remember", "compile", "new-page") for who in CALLERS[1:]},
    }
)

#: Under the policy of :func:`_matrix_config`, on the base branch.
BEFORE = _table({"owner": OPS})

#: Under the same policy, now.
AFTER = _table(
    {
        "owner": OPS,
        "person": ("read-main",),
        "service": ("read-main", "remember"),
    }
)

#: Every cell that changed, and the grant that asks for it.
CHANGED = {
    "person read-main": "grant `person:remote` read on main, now matched",
    "service read-main": "grant `service:bot` read on main, now matched",
    "service remember": "grant `service:bot` write on main: new raw intake needs `write`",
}


def test_an_install_with_no_policy_answers_exactly_as_before(tmp_path: Path) -> None:
    assert matrix(tmp_path, policy=False) == NO_POLICY


def test_the_policy_matrix_changes_only_the_cells_a_grant_asks_for(tmp_path: Path) -> None:
    assert matrix(tmp_path, policy=True) == AFTER
    assert {cell for cell in AFTER if AFTER[cell] != BEFORE[cell]} == set(CHANGED)
    # Nothing was taken away, and nothing was given that no grant names.
    assert all(AFTER[cell] == "allow" for cell in CHANGED)


# -- the decision log is not a condition of the owner's local work ---------------------


def test_an_unwritable_log_stops_remote_callers_and_never_the_local_owner(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    writable = matrix(tmp_path / "a", policy=True)
    with caplog.at_level("WARNING", logger="athenaeum.access.authorization"):
        broken = matrix(tmp_path / "b", policy=True, broken_log=True)
    for op in OPS:
        assert broken[f"owner {op}"] == writable[f"owner {op}"] == "allow"
        for who in CALLERS[1:]:
            assert broken[f"{who} {op}"] == "deny"
    # The lost rows are warned about once and counted, as on an install with no policy.
    assert caplog.text.count("access decision not logged") == 1


@pytest.mark.parametrize("who", ["hook", "scheduled", "stdio"])
def test_every_local_owner_route_keeps_working_with_an_unwritable_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    from athenaeum.access import authorization
    from athenaeum.access.audit import AuditUnwritable

    def unwritable(**_fields: Any) -> Any:
        raise AuditUnwritable("the access decision log is unwritable: test")

    caller = {
        "hook": access.context.hook(),
        "scheduled": access.context.scheduled(),
        "stdio": access.context.stdio("editor"),
    }[who]
    authz = access.authorizer(
        _matrix_config(True), make_knowledge(tmp_path), cache_dir=tmp_path / "c"
    )
    monkeypatch.setattr(authorization, "log_decision", unwritable)
    assert authz.check(caller, "read", MAIN).allowed
    assert authz.check(caller, "put", MAIN).allowed
    assert authz.check_intake(caller, MAIN).allowed


def test_a_local_caller_who_is_not_the_owner_is_still_stopped_by_an_unwritable_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dropped file and a recorded actor who is not the operator are local, not the owner."""
    from athenaeum.access import authorization
    from athenaeum.access.audit import AuditUnwritable
    from athenaeum.access.vocab import Right

    def unwritable(**_fields: Any) -> Any:
        raise AuditUnwritable("the access decision log is unwritable: test")

    config = _matrix_config(True)
    config["access"]["grants"].append({"to": "anyone", "rights": ["read"], "on": "main"})
    config["access"]["grants"].append({"to": "person:remote", "rights": ["approve"], "on": "main"})
    authz = access.authorizer(config, make_knowledge(tmp_path), cache_dir=tmp_path / "c")
    recorded = {"id": "person:remote", "kind": "person", "proof": "local-account", "channel": "cli"}
    assert authz.check_recorded(recorded, Right.APPROVE).allowed
    monkeypatch.setattr(authorization, "log_decision", unwritable)
    denied = authz.check(access.context.file_drop(), "read", MAIN)
    assert not denied.allowed and denied.reason == "audit-unwritable"
    verdict = authz.check_recorded(recorded, Right.APPROVE)
    assert not verdict.allowed and verdict.reason.value == "audit-unwritable"


# -- the migration's read-set check resolves a subject as a live caller is resolved -----


def _read_set_check(registry_ids: list[str]) -> Any:
    from athenaeum.access import migrate
    from athenaeum.access.principals import parse_principals

    block = config_with([{"to": "person:ada", "rights": ["read"], "on": "main"}])["access"]
    page = migrate.PageInfo("main/p.md", MAIN, "p.md", {})
    subjects = [migrate.Subject("person:ada", False, (), lambda _page: True)]
    registry = parse_principals(
        yaml.safe_dump({"version": 2, "people": [{"id": pid} for pid in registry_ids]})
    )
    return migrate.check_read_sets(block, [page], {page.key: MAIN}, subjects, registry)


def test_the_read_set_check_passes_when_a_caller_resolves_to_the_grantee() -> None:
    result = _read_set_check(["ada"])
    assert result.ok and result.rows[0].after == 1 and not result.rows[0].unmatched


def test_the_read_set_check_fails_when_no_caller_resolves_to_the_grantee() -> None:
    result = _read_set_check(["someone-else"])
    assert not result.ok
    assert result.rows[0].unmatched and result.rows[0].after == 0


# -- the documented recipe: single owner, one remote identity ---------------------------

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "guides" / "access-migration.md"
RECIPE_ISSUER = "https://idp.example.org/"
RECIPE_SUBJECT = "auth0|example-subject"


def _recipe(marker: str) -> dict[str, Any]:
    """The YAML block the guide publishes under ``<!-- recipe:<marker> -->``."""
    text = GUIDE.read_text(encoding="utf-8")
    after = text.split(f"<!-- recipe:{marker} -->", 1)[1]
    return yaml.safe_load(after.split("```yaml", 1)[1].split("```", 1)[0])


class RecipeWorld(World):
    """The recipe as published, served the way the guide says to serve it."""

    def __init__(self, tmp_path: Path, issuer: _FakeIssuer, *, registry_iss: str = ISSUER) -> None:
        from athenaeum.mcp_server import create_server
        from athenaeum.remote_policy import build_remote_policy

        local._reset_store_locations()
        self.issuer = issuer
        self.config = {**config_with(None), **_recipe("single-owner-policy")}
        principals = _recipe("single-owner-principals")
        assert principals["people"][0]["identities"] == [
            {"iss": RECIPE_ISSUER, "sub": RECIPE_SUBJECT}
        ]
        # The fake issuer signs as ISSUER; the recipe's own identity is swapped for it.
        principals["people"][0]["identities"] = [{"iss": registry_iss, "sub": ALLOWED_SUBJECT}]
        self.knowledge = make_knowledge(tmp_path, principals)
        self.cache = tmp_path / "cache"
        auth = _serve_auth(allowed_identities=frozenset({ALLOWED_SUBJECT, STRANGER_SUBJECT}))
        with acting_as(access.context.serve()), access.authorizing():
            self.store = facade_for(self.knowledge, self.config)
            self.refusal = access.startup_refusal(
                self.config, store=self.store, transport="http", authenticated=True
            )
            self.server = create_server(
                self.store,
                cache_dir=self.cache,
                config=self.config,
                transport="http",
                serve_auth=auth,
                jwks_http_client=issuer.http_client(),
                remote_policy=build_remote_policy(profile="remote", sensitive_reads=False),
            )
            self.app = self.server.http_app(path="/mcp")


def test_the_single_owner_recipe_works_as_the_guide_says(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = RecipeWorld(tmp_path, issuer)
    assert world.refusal is None  # the server may start
    # The mapped identity reads the wiki, and remember works for it.
    error, text = world.call(ALLOWED_SUBJECT, "recall", query="widget")
    assert not error and "Open Widget" in text
    assert "remember" in world.call(ALLOWED_SUBJECT)
    error, text = world.call(ALLOWED_SUBJECT, "remember", content="the zephyr fact")
    assert not error, text
    assert "the zephyr fact" in world.raw_text()
    # A signed-in caller the registry does not list reads and writes nothing.
    error, text = world.call(STRANGER_SUBJECT, "recall", query="widget")
    assert error and "not-permitted" in text and "Open Widget" not in text
    error, text = world.call(STRANGER_SUBJECT, "remember", content="the stranger fact")
    assert error and "the stranger fact" not in world.raw_text()
    # Sensitive values stay withheld: the ceiling is off, and the remote role holds
    # nothing on the location they live in.
    error, text = world.call(ALLOWED_SUBJECT, "recall", query="widget", include_sensitive=True)
    assert not error and "sensitive_reads: off" in text
    authz = access.authorizer(world.config, world.knowledge, cache_dir=world.cache)
    remote = access.context.http((ISSUER, ALLOWED_SUBJECT), "client")
    assert authz.check(remote, "read", MAIN).allowed
    assert not authz.check(remote, "read", "excluded").allowed
    assert not authz.check(remote, "put", MAIN).allowed  # no compile: pages stay the owner's


def test_the_recipe_role_does_not_hold_compile_or_an_act() -> None:
    block = _recipe("single-owner-policy")["access"]
    assert block["roles"]["remote"] == ["read", "propose", "write"]
    assert not [g for g in block["grants"] if g["to"] in ("anyone", "everyone")]


def test_nothing_to_migrate_says_flags_cannot_be_seen_and_points_at_the_recipe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.cli import main

    knowledge = make_knowledge(tmp_path, None)
    (knowledge / "athenaeum.yaml").write_text("search_backend: keyword\n", encoding="utf-8")
    assert main(["access", "migrate", "--path", str(knowledge)]) == 0
    out = capsys.readouterr().out
    assert "nothing to migrate" in out
    assert "flags" in out and "cannot be seen" in out
    assert "Single owner, one remote identity" in out
    assert "## Single owner, one remote identity" in GUIDE.read_text(encoding="utf-8")


def test_a_registry_person_whose_id_is_owner_is_not_the_installs_owner_over_http(
    tmp_path: Path,
) -> None:
    """The bare id ``owner`` used to equal the default operator id and match ``owner`` grants."""
    principals = {
        "version": 2,
        "people": [{"id": "owner", "identities": [{"iss": ISSUER, "sub": ALLOWED_SUBJECT}]}],
    }
    knowledge = make_knowledge(tmp_path, principals)
    authz = access.authorizer(config_with(GRANTS), knowledge, cache_dir=tmp_path / "cache")
    with acting_as(access.context.cli()):
        authz.preload_principals()
    caller = access.context.http((ISSUER, ALLOWED_SUBJECT), "client")
    resolved = authz.resolve_caller(caller)
    assert resolved is not None and resolved.ctx.person_id == "person:owner"
    assert not resolved.ctx.person_is_owner
    assert not authz.check(caller, "read", MAIN).allowed


# -- who the operator is ---------------------------------------------------------------

_IDENT = [{"iss": ISSUER, "sub": ALLOWED_SUBJECT}]
_ME = {"version": 2, "people": [{"id": "me", "identities": _IDENT}]}
_NAMED_OWNER = {"version": 2, "people": [{"id": "owner", "identities": _IDENT}]}
_BOT_ONLY = {
    "version": 2,
    "people": [{"id": "x"}],
    "services": [{"id": "bot", "owner": "x", "identities": _IDENT}],
}
OWNER_ONLY: list[dict[str, Any]] = [
    {"to": "owner", "rights": ALL_RIGHTS, "on": "main"},
    {"to": "operator", "rights": ["read"], "on": "main"},
]


def _preloaded_authorizer(tmp_path: Path, config: dict[str, Any], principals: Any) -> Any:
    def as_operator(work: Any) -> None:
        with acting_as(access.context.cli()):
            work()

    knowledge = make_knowledge(tmp_path, principals)
    authz = access.authorizer(config, knowledge, cache_dir=tmp_path / "cache")
    with acting_as(access.context.cli()):
        authz.preload_principals(as_operator)
    return authz


@pytest.mark.parametrize(
    ("operator", "principals", "person", "owner"),
    [
        # No operator named: nobody the registry lists is the owner, whatever its id.
        (None, _NAMED_OWNER, "person:owner", False),
        # The bare spelling and the grant spelling name the same registry person.
        ("me", _ME, "person:me", True),
        ("person:me", _ME, "person:me", True),
        # A service can be the operator, spelled either way.
        ("service:bot", _BOT_ONLY, "service:bot", True),
        ("bot", _BOT_ONLY, "service:bot", True),
        # An operator that names somebody else.
        ("person:someone-else", _ME, "person:me", False),
    ],
)  # fmt: skip
def test_operator_spellings_name_the_same_registry_principal(
    tmp_path: Path, operator: str | None, principals: dict[str, Any], person: str, owner: bool
) -> None:
    authz = _preloaded_authorizer(tmp_path, config_with(OWNER_ONLY, operator), principals)
    caller = access.context.http((ISSUER, ALLOWED_SUBJECT), "client")
    resolved = authz.resolve_caller(caller)
    assert resolved is not None and resolved.ctx.person_id == person
    assert resolved.ctx.person_is_owner is owner
    decision = authz.check(caller, "read", MAIN)
    assert decision.allowed is owner
    assert authz.check(caller, "put", MAIN).allowed is owner


def test_the_operator_grantee_matches_either_spelling(tmp_path: Path) -> None:
    grants = [{"to": "operator", "rights": ["read"], "on": "main"}]
    for i, operator in enumerate(("me", "person:me")):
        authz = _preloaded_authorizer(tmp_path / str(i), config_with(grants, operator), _ME)
        caller = access.context.http((ISSUER, ALLOWED_SUBJECT), "client")
        assert authz.check(caller, "read", MAIN).allowed
        assert not authz.check(caller, "put", MAIN).allowed


def test_a_bare_operator_still_matches_the_local_operator_grants(tmp_path: Path) -> None:
    """``operator: me`` on the command line: the principal is ``me``, as it always was."""
    grants = [{"to": "operator", "rights": ["read"], "on": "main"}]
    authz = _preloaded_authorizer(tmp_path, config_with(grants, "me"), _ME)
    assert authz.check(access.context.cli(), "read", MAIN).allowed


def _unwritable(**_fields: Any) -> Any:
    from athenaeum.access.audit import AuditUnwritable

    raise AuditUnwritable("the access decision log is unwritable: test")


def test_the_owner_over_http_is_refused_when_the_log_is_unwritable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.access import authorization

    authz = _preloaded_authorizer(tmp_path, config_with(OWNER_ONLY, "person:me"), _ME)
    caller = access.context.http((ISSUER, ALLOWED_SUBJECT), "client")
    assert authz.check(caller, "read", MAIN).allowed
    monkeypatch.setattr(authorization, "log_decision", _unwritable)
    for decision in (
        authz.check(caller, "read", MAIN),
        authz.check(caller, "put", MAIN),
        authz.check_intake(caller, MAIN),
    ):
        assert not decision.allowed and decision.reason == "audit-unwritable"


def _ctx(**fields: Any) -> Any:
    from athenaeum.access.authorization import _Resolved
    from athenaeum.access.decision import AccessContext
    from athenaeum.access.vocab import PrincipalKind

    base: dict[str, Any] = {
        "policy": None,
        "principal_id": "owner",
        "kind": PrincipalKind.PERSON,
        "known": True,
        "active": True,
        "is_owner": True,
    }
    base.update(fields)
    ctx = AccessContext(**base)
    return _Resolved(ctx, ctx.kind, ctx.principal_id)


def test_who_counts_as_the_local_owner() -> None:
    from athenaeum.access.authorization import _local_owner
    from athenaeum.access.vocab import Channel, PrincipalKind

    agent = {"kind": PrincipalKind.AGENT, "is_owner": False, "channel": Channel.STDIO}
    assert _local_owner(_ctx(channel=Channel.CLI))
    assert _local_owner(_ctx(channel=Channel.SCHEDULED))
    assert _local_owner(_ctx(**agent, person_id="owner", person_is_owner=True))
    assert not _local_owner(None)
    # The owner over HTTP is not local.
    assert not _local_owner(_ctx(channel=Channel.HTTP))
    assert not _local_owner(
        _ctx(**{**agent, "channel": Channel.HTTP}, person_id="owner", person_is_owner=True)
    )
    # A local agent whose person is not the owner, or is unknown or inactive.
    assert not _local_owner(_ctx(**agent, person_id="person:x", person_is_owner=False))
    assert not _local_owner(
        _ctx(**agent, person_id="owner", person_is_owner=True, person_known=False)
    )
    assert not _local_owner(
        _ctx(**agent, person_id="owner", person_is_owner=True, person_active=False)
    )
    # A local caller who is not the owner, or is not known or not active.
    assert not _local_owner(_ctx(channel=Channel.CLI, is_owner=False))
    assert not _local_owner(_ctx(channel=Channel.CLI, known=False))
    assert not _local_owner(_ctx(channel=Channel.CLI, active=False))


def test_doctor_says_who_the_operator_is(tmp_path: Path) -> None:
    from athenaeum import doctor

    def row(operator: str | None, principals: Any, sub: str) -> Any:
        knowledge = make_knowledge(tmp_path / sub, principals)
        config = config_with(OWNER_ONLY, operator)
        with acting_as(access.context.cli()):
            return doctor.check_access_operator(root_store(knowledge), config)

    named = row("me", _ME, "a")
    assert named.name == "access_operator" and named.status == "ok"
    assert "person:me" in named.detail and "over HTTP" in named.detail
    assert "1 linked identity" in named.detail and ALLOWED_SUBJECT not in named.detail
    assert "local account only" in row(None, _ME, "b").detail
    missing = row("person:nobody", _ME, "c")
    assert missing.status == "warn" and "names no person or service" in missing.detail
    with acting_as(access.context.cli()):
        none = doctor.check_access_operator(
            root_store(make_knowledge(tmp_path / "d", None)), config_with(None)
        )
    assert none.status == "ok" and "no access: policy" in none.detail


# -- the start-up block ends ------------------------------------------------------------


def test_building_a_server_leaves_the_ambient_caller_as_it_was(tmp_path: Path) -> None:
    from athenaeum.mcp_server import create_server
    from athenaeum.request_context import current_caller

    config = config_with(GRANTS)
    knowledge = make_knowledge(tmp_path)
    with acting_as(access.context.serve()), access.authorizing():
        create_server(facade_for(knowledge, config), cache_dir=tmp_path / "cache", config=config)
        after = current_caller()
    assert after is not None and after.system_name == "serve" and after.kind == "anonymous"


# -- removing or revoking an identity takes effect without a restart --------------------


def _alice() -> Any:
    return access.context.http((ISSUER, ALLOWED_SUBJECT), "client")


def _write_principals(tmp_path: Path, principals: dict[str, Any]) -> None:
    (tmp_path / "knowledge" / "principals.yaml").write_text(
        yaml.safe_dump(principals), encoding="utf-8"
    )


def test_a_removed_identity_stops_resolving_once_the_file_is_looked_at_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.access import authorization

    config = config_with(GRANTS)
    authz = _preloaded_authorizer(tmp_path, config, PRINCIPALS)
    assert authz.check(_alice(), "read", MAIN).allowed
    removed = json.loads(json.dumps(PRINCIPALS))
    removed["people"][0]["identities"] = []
    _write_principals(tmp_path, removed)
    # Inside the window the file is not looked at: the bound is the window.
    assert authz.check(_alice(), "read", MAIN).allowed
    monkeypatch.setattr(authorization, "REGISTRY_RECHECK_SECONDS", 0.0)
    assert not authz.check(_alice(), "read", MAIN).allowed
    # Every authorizer of the root, old or new, sees the same registry.
    fresh = access.authorizer(config, tmp_path / "knowledge", cache_dir=tmp_path / "cache")
    assert not fresh.check(_alice(), "read", MAIN).allowed
    assert not fresh.check_intake(_alice(), MAIN).allowed


def test_the_recheck_window_is_a_few_seconds() -> None:
    from athenaeum.access import authorization

    assert 0 < authorization.REGISTRY_RECHECK_SECONDS <= 10


@pytest.mark.parametrize("damage", ["deleted", "malformed"])
def test_a_registry_that_is_gone_or_broken_resolves_nobody_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, damage: str
) -> None:
    from athenaeum.access import authorization

    authz = _preloaded_authorizer(tmp_path, config_with(GRANTS), PRINCIPALS)
    assert authz.check(_alice(), "read", MAIN).allowed
    path = tmp_path / "knowledge" / "principals.yaml"
    if damage == "deleted":
        path.unlink()
    else:
        path.write_text("version: 2\npeople: [not, a, mapping\n", encoding="utf-8")
    monkeypatch.setattr(authorization, "REGISTRY_RECHECK_SECONDS", 0.0)
    with caplog.at_level("WARNING", logger=authorization.__name__):
        assert not authz.check(_alice(), "read", MAIN).allowed
    assert "can no longer be read" in caplog.text
    # Putting a good file back resolves the caller again.
    _write_principals(tmp_path, PRINCIPALS)
    assert authz.check(_alice(), "read", MAIN).allowed


@pytest.mark.parametrize(
    ("field", "when", "resolves"),
    [
        ("revoked_at", "2020-01-01T00:00:00Z", False),
        ("revoked_at", "2999-01-01T00:00:00Z", True),
        ("valid_from", "2999-01-01T00:00:00Z", False),
        ("valid_from", "2020-01-01T00:00:00Z", True),
    ],
)
def test_an_identity_link_is_honoured_only_inside_its_dates(
    tmp_path: Path, field: str, when: str, resolves: bool
) -> None:
    principals = json.loads(json.dumps(PRINCIPALS))
    principals["people"][0]["identities"][0][field] = when
    authz = _preloaded_authorizer(tmp_path, config_with(GRANTS), principals)
    assert authz.check(_alice(), "read", MAIN).allowed is resolves


# -- a remote caller is told one thing, by every tool -----------------------------------

NOT_PERMITTED = "athenaeum: not-permitted"


def test_every_tool_gives_a_remote_caller_without_the_right_the_same_answer(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    from athenaeum.access.exposure import TOOL_RIGHTS
    from athenaeum.remote_policy import ACT_TOOLS

    world = World(tmp_path, issuer)
    refused = 0
    for sub, holds_read in ((STRANGER_SUBJECT, False), (ALLOWED_SUBJECT, True)):
        for name, right in sorted(TOOL_RIGHTS.items()):
            if holds_read and right.value == "read":
                continue  # the mapped reader may call it
            error, text = world.call(sub, name)
            assert error, (sub, name, text)
            for leak in (str(tmp_path), MAIN, "unknown-principal", "no-grant", "refused on"):
                assert leak not in text, (sub, name, text)
            if name in ACT_TOOLS and "not-permitted" not in text:
                continue  # an act is not served over HTTP at all
            assert text == NOT_PERMITTED, (sub, name, text)
            refused += 1
    assert refused >= len(TOOL_RIGHTS) - len(ACT_TOOLS)


def test_a_refusal_inside_a_tool_is_the_same_answer(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    """The reader is listed ``recall`` but a write inside any tool is refused the same way."""
    world = World(tmp_path, issuer)

    @world.server.tool
    def probe_write() -> str:
        """Write a page as the caller."""
        world.store.pages.put("x.md", b"x")
        return "written"

    error, text = world.call(ALLOWED_SUBJECT, "probe_write")
    assert error and text == NOT_PERMITTED


def test_a_remote_caller_is_not_told_where_a_page_is_on_the_server(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = World(tmp_path, issuer)
    error, text = world.call(
        ALLOWED_SUBJECT, "read_entity", uid="openwidget1", entity_class="reference"
    )
    assert not error, text
    payload = json.loads(text)
    assert payload["page_path"] == "wiki/open-widget.md"
    assert str(tmp_path) not in text


def test_a_local_caller_still_gets_the_page_path(tmp_path: Path) -> None:
    world = World(tmp_path, None, http=False)
    error, text = world.call_local("read_entity", uid="openwidget1", entity_class="reference")
    assert not error and json.loads(text)["page_path"].startswith(str(world.knowledge))


# -- write does not let a remote caller declare authority -------------------------------


def _remembered(world: World) -> dict[str, Any]:
    from athenaeum.models import parse_frontmatter

    files = [p for p in (world.knowledge / "raw").rglob("*.md") if p.is_file()]
    assert len(files) == 1, files
    meta, _body = parse_frontmatter(files[0].read_text(encoding="utf-8"))
    return meta


@pytest.mark.parametrize(
    "declared",
    ["linkedin:someone", "api:vendor:2026-01-01", "user:owner", {"_source": "witnessed:owner"}],
)
def test_a_write_only_remote_callers_declared_source_ranks_as_any_remote_note(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any, declared: Any
) -> None:
    from athenaeum.access.effective_token import effective_source_token

    world = World(tmp_path, issuer)
    error, text = world.call(SERVICE_SUBJECT, "remember", content="a fact", sources=declared)
    assert not error and "unverified remote note" in text, text
    meta = _remembered(world)
    assert effective_source_token(meta, world.config) == "remote"
    # What was declared is kept, as a declaration.
    assert json.dumps(declared, sort_keys=True) in meta["source"]["notes"]
    assert "field_sources" not in meta


def test_a_write_only_remote_caller_cannot_exempt_a_note_from_capture_rules(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = World(tmp_path, issuer)
    content = (
        "---\nexplicit_remember: true\nsource_type: user-stated\n"
        "field_sources: {name: 'user:owner'}\nasserter: {iss: x, sub: y}\n---\n\na fact\n"
    )
    error, text = world.call(SERVICE_SUBJECT, "remember", content=content, explicit_request=True)
    assert not error and "explicit_request" in text, text
    meta = _remembered(world)
    for key in ("explicit_remember", "source_type", "field_sources", "asserter"):
        assert key not in meta, (key, meta)


def test_a_remote_caller_who_holds_compile_declares_as_before(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = World(tmp_path, issuer, grants=OWNER_ONLY, principals=_ME, operator="person:me")
    error, text = world.call(
        ALLOWED_SUBJECT,
        "remember",
        content="a fact",
        sources="api:vendor:2026-01-01",
        explicit_request=True,
    )
    assert not error and "unverified remote note" not in text, text
    meta = _remembered(world)
    assert meta["source"] == "api:vendor:2026-01-01" and meta["explicit_remember"] is True


def test_a_remote_reader_is_not_told_that_the_log_is_why(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller who may read, refused because the log is unwritable, gets the same answer."""
    from athenaeum.access import authorization

    world = World(tmp_path, issuer)
    monkeypatch.setattr(authorization, "log_decision", _unwritable)
    error, text = world.call(ALLOWED_SUBJECT, "recall", query="widget")
    assert error and text == NOT_PERMITTED


def test_a_registry_replaced_by_a_link_out_of_the_store_resolves_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum.access import authorization

    authz = _preloaded_authorizer(tmp_path, config_with(GRANTS), PRINCIPALS)
    assert authz.check(_alice(), "read", MAIN).allowed
    outside = tmp_path / "outside.yaml"
    outside.write_text(yaml.safe_dump(PRINCIPALS), encoding="utf-8")
    path = tmp_path / "knowledge" / "principals.yaml"
    path.unlink()
    path.symlink_to(outside)
    monkeypatch.setattr(authorization, "REGISTRY_RECHECK_SECONDS", 0.0)
    with caplog.at_level("WARNING", logger=authorization.__name__):
        assert not authz.check(_alice(), "read", MAIN).allowed
    assert "can no longer be read" in caplog.text


def test_any_failure_to_reread_the_registry_resolves_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.access import authorization, principals

    authz = _preloaded_authorizer(tmp_path, config_with(GRANTS), PRINCIPALS)
    assert authz.check(_alice(), "read", MAIN).allowed
    _write_principals(tmp_path, {**PRINCIPALS, "people": PRINCIPALS["people"] + [{"id": "z"}]})

    def boom(_path: Any) -> Any:
        raise RuntimeError("an error nobody planned for")

    monkeypatch.setattr(principals, "load_principals", boom)
    monkeypatch.setattr(authorization, "REGISTRY_RECHECK_SECONDS", 0.0)
    assert not authz.check(_alice(), "read", MAIN).allowed


@pytest.mark.parametrize(
    ("principal", "operator", "same"),
    [
        ("person:me", "me", True),
        ("service:me", "me", True),
        ("person:me", "person:me", True),
        ("me", "me", True),
        # A bare operator matches only the two registry kinds.
        ("x:me", "me", False),
        ("group:me", "me", False),
        ("agent:me", "me", False),
        # A spelled-out kind is exact.
        ("service:me", "person:me", False),
        ("person:me", "service:me", False),
        ("me", "person:me", False),
        ("person:me2", "me", False),
        (None, "me", False),
        ("", "me", False),
    ],
)
def test_which_principal_an_operator_spelling_names(
    principal: str | None, operator: str, same: bool
) -> None:
    assert access.names_operator(principal, operator) is same


def test_the_recipe_refuses_the_two_queue_tools_that_write_into_the_wiki(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    world = RecipeWorld(tmp_path, issuer)
    assert {"raise_decision", "set_capture_rule"} <= set(world.call(ALLOWED_SUBJECT))
    error, text = world.call(
        ALLOWED_SUBJECT, "raise_decision", question="Blue?", context="lab", entity="Lab"
    )
    assert error and "not-permitted" in text
    (world.knowledge / "wiki" / "_schema").mkdir(exist_ok=True)
    (world.knowledge / "wiki" / "_schema" / "tags.md").write_text(
        "| Tag | U |\n|---|---|\n| personal | x |\n", encoding="utf-8"
    )
    error, text = world.call(ALLOWED_SUBJECT, "set_capture_rule", verdict="never", tag="personal")
    assert error and "not-permitted" in text


def test_serve_help_says_which_right_the_queue_tools_need(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from athenaeum.cli import main

    with pytest.raises(SystemExit):
        main(["serve", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "raise_decision and set_capture_rule write into the wiki and need compile" in text


def test_a_registry_issuer_without_the_tokens_exact_text_is_not_listed(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    other = ISSUER.rstrip("/") if ISSUER.endswith("/") else ISSUER + "/"
    world = RecipeWorld(tmp_path, issuer, registry_iss=other)
    error, text = world.call(ALLOWED_SUBJECT, "recall", query="widget")
    assert error and "not-permitted" in text


def test_the_guide_says_to_ignore_the_registry_before_creating_it(tmp_path: Path) -> None:
    text = " ".join(GUIDE.read_text(encoding="utf-8").split())
    before = text.split("<!-- recipe:single-owner-principals -->", 1)[0]
    assert "echo principals.yaml >> .gitignore" in before
    assert "trailing slash included" in text

    from athenaeum.storage.backends.git import _commit_all

    repo = tmp_path / "repo"
    repo.mkdir()
    run = functools.partial(subprocess.run, cwd=repo, check=True, capture_output=True, text=True)
    run(["git", "init", "-q"])
    run(["git", "config", "user.email", "t@example.org"])
    run(["git", "config", "user.name", "t"])
    (repo / ".gitignore").write_text("principals.yaml\n", encoding="utf-8")
    (repo / "principals.yaml").write_text("people: []\n", encoding="utf-8")
    (repo / "page.md").write_text("x\n", encoding="utf-8")
    assert _commit_all(repo, "snapshot")
    assert run(["git", "ls-files"]).stdout.split() == [".gitignore", "page.md"]
