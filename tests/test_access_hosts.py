# SPDX-License-Identifier: Apache-2.0
"""Store conditions: host allow-list, client type and allowed model providers (athenaeum#3297)."""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from athenaeum import access
from athenaeum.access import authorization
from athenaeum.access.decision import ADVISORY_STDIO_HOST, CLIENT_PROOF_SENTENCE, decide
from athenaeum.access.policy import PolicyError, compile_policy
from athenaeum.access.vocab import Channel, IdentityProof, PrincipalKind, Reason, Right
from athenaeum.librarian import _arm_run_deadline, _run_preconditions
from athenaeum.provider import VALID_PROVIDERS, build_llm_client
from athenaeum.storage import local
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
from tests.test_librarian_run_phases import _make_ctx

MAIN = DEFAULT_ADAPTER_NAME
PERSON = ("https://idp.example", "bob")


def _block(**main: Any) -> dict[str, Any]:
    """An ``access:`` block with a public and a confidential registered host."""
    return {
        "version": 2,
        "operator": "person:ada",
        "hosts": {
            "web": {"client": "example-web-widget", "type": "public"},
            "desk": {"client": "example-desk-app", "type": "confidential"},
        },
        "stores": {"main": {"location": MAIN, **main}},
        "grants": [
            {"to": "anyone", "rights": ["read"], "on": "main"},
            {"to": "owner", "rights": ["read", "compile"], "on": "main"},
        ],
    }


def _authz(tmp_path: Path, block: dict[str, Any]) -> authorization.AccessAuthorizer:
    from athenaeum.access.principals import Link, Principal, PrincipalRegistry

    registry = PrincipalRegistry(
        version=2,
        principals=(Principal(id="person:bob", label="Bob", kind="person"),),
        links=(Link(identity_key=PERSON, principal_id="person:bob"),),
    )
    return authorization.AccessAuthorizer(
        {"storage": {"history": "none"}, "access": block},
        tmp_path,
        cache_dir=tmp_path / "cache",
        principals=registry,
    )


def _rows(tmp_path: Path) -> list[dict[str, Any]]:
    led = local.ledger("access_decision_log", cache_dir=tmp_path / "cache", key="main")
    return list(led.iter_reversed())[::-1]


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    local._reset_store_locations()
    yield
    local._reset_store_locations()


# -- AC: an unregistered client is refused ----------------------------------------


def test_an_unregistered_client_is_refused_for_every_call(tmp_path: Path) -> None:
    authz = _authz(tmp_path, _block())
    stranger = access.context.http(PERSON, "some-other-app")
    for op in ("read", "get", "list", "put"):
        verdict = authz.check(stranger, op, MAIN)
        assert not verdict.allowed
        assert verdict.reason is not None and verdict.reason.startswith("host-not-allowed")
    assert _rows(tmp_path)[-1]["reason"] == "host-not-allowed"
    # a client that sends no client id at all is unregistered too
    assert not authz.check(access.context.http(PERSON, None), "read", MAIN).allowed
    # the same read from a registered client is granted ("anyone" may read)
    assert authz.check(access.context.http(PERSON, "example-web-widget"), "read", MAIN).allowed


def test_a_client_cannot_assert_its_own_registration(tmp_path: Path) -> None:
    authz = _authz(tmp_path, _block())
    forged = access.context.http(PERSON, "some-other-app", host="desk", client_type="confidential")
    assert not authz.check(forged, "read", MAIN).allowed


def test_without_a_hosts_block_no_client_is_refused(tmp_path: Path) -> None:
    block = _block()
    del block["hosts"]
    block["stores"] = {"main": {"location": MAIN}}
    authz = _authz(tmp_path, block)
    assert authz.check(access.context.http(PERSON, "some-other-app"), "read", MAIN).allowed


def test_the_decision_refuses_an_unregistered_client_before_any_grant() -> None:
    policy = compile_policy(_block())
    ctx = access.AccessContext(
        policy=policy, channel=Channel.HTTP, host=None, proof=IdentityProof.NONE
    )
    d = decide(ctx, Right.READ, f"loc:{MAIN}")
    assert (d.allowed, d.reason) == (False, Reason.HOST_NOT_ALLOWED)
    # a host id the policy does not list is as unregistered as none
    assert decide(replace(ctx, host="ghost"), Right.READ, f"loc:{MAIN}").reason is (
        Reason.HOST_NOT_ALLOWED
    )
    # local callers carry no client and are not asked
    local_ctx = replace(ctx, channel=Channel.CLI, known=True, active=True, is_owner=True)
    assert decide(local_ctx, Right.READ, f"loc:{MAIN}").allowed


# -- AC: a public client is refused on a confidential store -------------------------


def test_a_public_client_is_refused_on_a_confidential_store(tmp_path: Path) -> None:
    authz = _authz(tmp_path, _block(client_type=["confidential"]))
    public = authz.check(access.context.http(PERSON, "example-web-widget"), "read", MAIN)
    assert not public.allowed
    assert public.reason is not None and public.reason.startswith("client-type")
    assert _rows(tmp_path)[-1]["reason"] == "client-type"
    confidential = authz.check(access.context.http(PERSON, "example-desk-app"), "read", MAIN)
    assert confidential.allowed


def test_the_store_host_list_applies_to_reads_and_writes_over_http(tmp_path: Path) -> None:
    block = _block(hosts=["desk"])
    block["grants"].append({"to": "anyone", "rights": ["compile"], "on": "main"})
    authz = _authz(tmp_path, block)
    web = access.context.http(PERSON, "example-web-widget")
    desk = access.context.http(PERSON, "example-desk-app")
    for op in ("read", "put"):
        assert not authz.check(web, op, MAIN).allowed
        assert authz.check(desk, op, MAIN).allowed


def test_the_refusal_says_what_a_client_id_proves(tmp_path: Path) -> None:
    authz = _authz(tmp_path, _block(client_type=["confidential"]))
    for client in ("some-other-app", "example-web-widget"):
        reason = authz.check(access.context.http(PERSON, client), "read", MAIN).reason
        assert reason is not None
        assert "public client id proves nothing about the software" in reason
        assert "confidential client id proves only" in reason
    assert "nothing about the software" in CLIENT_PROOF_SENTENCE


# -- AC: a stdio host condition is logged as advisory --------------------------------


def test_a_stdio_host_condition_is_logged_as_advisory(tmp_path: Path) -> None:
    # audit_reads is off, so a plain granted read would leave no row at all
    authz = _authz(
        tmp_path, _block(hosts=["desk"], client_type=["confidential"], audit_reads=False)
    )
    verdict = authz.check(access.context.stdio("Some Client"), "read", MAIN)
    assert verdict.allowed  # self-reported: advisory, not enforced
    rows = _rows(tmp_path)
    assert [r["reason_ref"] for r in rows] == [ADVISORY_STDIO_HOST]
    assert rows[0]["channel"] == "stdio" and rows[0]["outcome"] == "granted"


def test_a_stdio_decision_carries_the_advisory_and_other_channels_do_not() -> None:
    policy = compile_policy(_block(hosts=["desk"]))
    owner = access.AccessContext(
        policy=policy,
        principal_id="person:ada",
        kind=PrincipalKind.PERSON,
        known=True,
        active=True,
        is_owner=True,
        channel=Channel.STDIO,
        proof=IdentityProof.DECLARED,
    )
    d = decide(owner, Right.READ, f"loc:{MAIN}")
    assert d.allowed and d.advisories == (ADVISORY_STDIO_HOST,)
    assert decide(replace(owner, channel=Channel.CLI), Right.READ, f"loc:{MAIN}").advisories == ()
    # a store with no host condition and a policy with no hosts: nothing to advise on
    plain = _block()
    del plain["hosts"]
    plain_ctx = replace(owner, policy=compile_policy(plain))
    assert decide(plain_ctx, Right.READ, f"loc:{MAIN}").advisories == ()


# -- allowed_providers ----------------------------------------------------------------

UNIVERSE = ("api", "claude-cli")


def _two_stores() -> dict[str, Any]:
    block = _block()
    block["stores"] = {
        "a": {"location": "loc-a", "llm": ["api", "claude-cli"]},
        "b": {"location": "loc-b", "llm": ["claude-cli"]},
        "open": {"location": "loc-open"},
        "none": {"location": "loc-none", "llm": []},
    }
    block["grants"] = [{"to": "anyone", "rights": ["read"], "on": "a"}]
    return block


def test_allowed_providers_is_the_stores_llm_list_or_all_when_unset() -> None:
    policy = compile_policy(_two_stores())
    kw: dict[str, Any] = {"policy": policy, "universe": UNIVERSE}
    assert access.allowed_providers("b", **kw) == ("claude-cli",)
    assert access.allowed_providers("store:b", **kw) == ("claude-cli",)
    assert access.allowed_providers("loc:loc-b", **kw) == ("claude-cli",)
    assert access.allowed_providers("open", **kw) == UNIVERSE
    assert access.allowed_providers("none", **kw) == ()


def test_allowed_providers_of_two_stores_is_the_intersection() -> None:
    kw: dict[str, Any] = {"policy": compile_policy(_two_stores()), "universe": UNIVERSE}
    assert access.allowed_providers("a", "b", **kw) == ("claude-cli",)
    assert access.allowed_providers("b", "a", **kw) == ("claude-cli",)
    assert access.allowed_providers("a", "open", **kw) == UNIVERSE
    assert access.allowed_providers("b", "none", **kw) == ()
    assert access.allowed_providers("a", "b", "none", **kw) == ()


def test_allowed_providers_fails_closed_and_takes_the_policy_from_config() -> None:
    kw: dict[str, Any] = {"policy": compile_policy(_two_stores()), "universe": UNIVERSE}
    assert access.allowed_providers("typo", **kw) == ()  # a store that is not there
    assert access.allowed_providers("loc:unclaimed", **kw) == UNIVERSE  # no store, no condition
    assert access.allowed_providers("a", policy=PolicyError("x", "bad"), universe=UNIVERSE) == ()
    cfg = {"access": _two_stores()}
    assert access.allowed_providers("b", config=cfg, universe=UNIVERSE) == ("claude-cli",)
    # an install with no access block behaves as today: every provider
    assert access.allowed_providers("anything", config={}, universe=UNIVERSE) == UNIVERSE
    # provider ids are compared case-folded, as resolve_provider folds them
    shout = copy.deepcopy(_two_stores())
    shout["stores"]["b"]["llm"] = [" Claude-CLI "]
    assert access.allowed_providers("b", config={"access": shout}, universe=UNIVERSE) == (
        "claude-cli",
    )


def test_llm_must_be_a_list_of_provider_names() -> None:
    bad = _block(llm=[1])
    with pytest.raises(PolicyError):
        compile_policy(bad)
    assert compile_policy(_block(llm="api")).stores["main"]["llm"] == "api"


# -- AC: compiling a store with llm: [x] never calls another provider -----------------


class _ProviderSpy:
    """A fake provider factory that records which provider each client was built for."""

    def __init__(self) -> None:
        self.built: list[str] = []

    def __call__(self, provider: str, **_: Any) -> object:
        self.built.append(provider)
        return object()


def _compile_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, llm: list[str] | None) -> Any:
    for knob in ("CLASSIFY", "WRITE", "RESOLVE", "REASONING_T1", "REASONING_T2"):
        monkeypatch.delenv(f"ATHENAEUM_{knob}_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ATHENAEUM_LLM_PROVIDER", raising=False)
    knowledge_root = tmp_path / "knowledge"
    wiki_root = knowledge_root / "wiki"
    wiki_root.mkdir(parents=True)
    ctx = _make_ctx(
        tmp_path,
        knowledge_root=knowledge_root,
        wiki_root=wiki_root,
        dry_run=True,
        max_runtime=3600,
    )
    ctx.api_key = "sk-test"
    block = _block() if llm is None else _block(llm=llm)
    # the global provider is api; the write step is routed to claude-cli
    ctx.config = {"access": block, "llm": {"providers": {"write": "claude-cli"}}}
    return ctx


def test_compiling_a_store_with_llm_x_never_calls_another_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _compile_ctx(tmp_path, monkeypatch, ["claude-cli"])
    spy = _ProviderSpy()
    with (
        patch("athenaeum.librarian.preflight_provider", return_value=None),
        patch("athenaeum.provider._construct_client", spy),
    ):
        assert _run_preconditions(ctx) is None
        _arm_run_deadline(ctx)
    assert ctx.allowed_providers == ("claude-cli",)
    assert spy.built == ["claude-cli"]  # api was never constructed, let alone called
    assert ctx.write_client is not None
    # every step routed to the other provider is skipped, as with no client
    assert ctx.classify_client is ctx.resolve_client is None
    assert ctx.reasoning_t1_client is ctx.reasoning_t2_client is None


def test_a_store_with_no_allowed_provider_skips_every_llm_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _compile_ctx(tmp_path, monkeypatch, [])
    spy = _ProviderSpy()
    with (
        patch("athenaeum.librarian.preflight_provider", return_value=None),
        patch("athenaeum.provider._construct_client", spy),
    ):
        assert _run_preconditions(ctx) is None
        _arm_run_deadline(ctx)
    assert spy.built == []
    assert not any(
        getattr(ctx, f"{k}_client") is not None
        for k in ("classify", "write", "resolve", "reasoning_t1", "reasoning_t2")
    )


def test_a_store_with_no_llm_list_keeps_every_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _compile_ctx(tmp_path, monkeypatch, None)
    spy = _ProviderSpy()
    with (
        patch("athenaeum.librarian.preflight_provider", return_value=None),
        patch("athenaeum.provider._construct_client", spy),
    ):
        assert _run_preconditions(ctx) is None
        _arm_run_deadline(ctx)
    assert ctx.allowed_providers == tuple(VALID_PROVIDERS)
    assert sorted(spy.built) == ["api", "claude-cli"]


def test_the_provider_factory_never_substitutes_another_provider() -> None:
    spy = _ProviderSpy()
    with patch("athenaeum.provider._construct_client", spy):
        refused = build_llm_client(
            {}, aspect="compile", api_key="sk-test", allowed_providers=("claude-cli",)
        )
        assert refused is None and spy.built == []
        allowed = build_llm_client({}, aspect="compile", api_key="sk-test")
        assert allowed is not None and spy.built == ["api"]


def test_the_provider_module_imports_no_access_code() -> None:
    import ast

    import athenaeum.provider as provider

    tree = ast.parse(Path(provider.__file__).read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names += [f"{node.module}.{a.name}" for a in node.names]
    assert not [n for n in names if n == "athenaeum.access" or n.startswith("athenaeum.access.")]


# -- every routine that builds a client passes the allowed providers -------------------

#: Call sites that send no store content to a model, with why. Anything else
#: that calls ``build_llm_client`` / ``get_or_build`` must pass ``allowed_providers=``.
_EXEMPT_CLIENT_SITES = {
    # shadow-parity measurement: builds with ``config=None`` and runs a curated cases
    # file, never a store's content
    ("_cmd_measure.py", "build_llm_client"),
    # reachability probe: builds a client only to report whether the tier is callable;
    # the client is never asked anything
    ("_cmd_calibration.py", "build_llm_client"),
}


def test_every_client_site_passes_the_allowed_providers() -> None:
    import ast

    import athenaeum

    root = Path(athenaeum.__file__).parent
    missing: list[str] = []
    seen = 0
    # Every module, subpackages included: a client built anywhere is a place store
    # content could leave from.
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel == "provider.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
            if name not in ("build_llm_client", "get_or_build"):
                continue
            seen += 1
            if (rel, name) in _EXEMPT_CLIENT_SITES:
                continue
            if not any(k.arg == "allowed_providers" for k in node.keywords):
                missing.append(f"{rel}:{node.lineno}")
    assert seen > 15
    assert not missing, f"client built without allowed_providers=: {missing}"


def test_a_client_built_before_the_preconditions_still_asks_the_store(tmp_path: Path) -> None:
    """``RunContext.allowed_providers`` unset is not "any provider": the audit-on-touch
    client resolves the store's list itself when it is built first."""
    ctx = _make_ctx(tmp_path)
    ctx.config = {"access": {"stores": {}}}
    assert ctx.allowed_providers is None
    seen: list[Any] = []

    def fake_build(*args: Any, **kwargs: Any) -> None:
        seen.append(kwargs.get("allowed_providers"))
        return None

    with (
        patch("athenaeum.librarian.store_allowed_providers", return_value=("claude-cli",)),
        patch("athenaeum.provider.build_llm_client", side_effect=fake_build),
    ):
        ctx.resolve_audit_on_touch_client()
    assert seen == [("claude-cli",)]
