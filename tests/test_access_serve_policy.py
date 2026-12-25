# SPDX-License-Identifier: Apache-2.0
"""A server under an ``access:`` policy that grants ``anyone`` nothing.

One world for the served surface: a store with one page, a policy whose grants
name the owner, one registry person and one registry service, and a fake issuer.
A real FastMCP client sends real signed tokens over the in-process transport.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import access
from athenaeum.request_context import acting_as
from athenaeum.storage import local
from athenaeum.storage.facade import facade_for
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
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


def config_with(grants: list[dict[str, Any]] | None) -> dict[str, Any]:
    """A store config; *grants* ``None`` is an install with no ``access:`` block."""
    config: dict[str, Any] = {"storage": {"history": "none"}, "search_backend": "keyword"}
    if grants is not None:
        config["access"] = {
            "version": 2,
            "contact_details": "readable",
            "stores": {"main": {"location": MAIN}},
            "grants": json.loads(json.dumps(grants)),
        }
    return config


def make_knowledge(tmp_path: Path, principals: dict[str, Any] | None = PRINCIPALS) -> Path:
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    (knowledge / "raw").mkdir()
    (knowledge / "wiki" / "open-widget.md").write_text(
        "---\nname: Open Widget\ntype: reference\naccess: open\n"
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
    ) -> None:
        from athenaeum.mcp_server import create_server

        local._reset_store_locations()
        self.issuer = issuer
        self.config = config_with(grants)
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
    from athenaeum.mcp_server import read_refused_message

    text = read_refused_message("audit-unwritable", local=True)
    assert "athenaeum access log verify" in text
    assert read_refused_message("audit-unwritable", local=False) == "athenaeum: not-permitted"


# -- the matrix: who may do what, before and after -------------------------------------

OFF = {"embedded": False, "recallable": False, "merge_eligible": False}
CALLERS = ("owner", "person", "service", "unmapped", "anonymous")
OPS = ("read-main", "read-vault", "write", "remember", "compile")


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
    creates a new one, ``compile`` puts a page.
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
    {"owner": OPS, **{who: ("read-main", "write", "remember", "compile") for who in CALLERS[1:]}}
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

    def __init__(self, tmp_path: Path, issuer: _FakeIssuer) -> None:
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
        principals["people"][0]["identities"] = [{"iss": ISSUER, "sub": ALLOWED_SUBJECT}]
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
