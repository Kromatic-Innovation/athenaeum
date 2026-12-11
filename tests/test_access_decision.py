# SPDX-License-Identifier: Apache-2.0
"""The pure access decision function (athenaeum#3289)."""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

import athenaeum.access as access
from athenaeum.access.decision import LOCAL_CHANNELS, AccessContext, Decision, decide
from athenaeum.access.policy import Policy, PolicyError, compile_policy
from athenaeum.access.vocab import Channel, IdentityProof, PrincipalKind, Reason, Right

FIXTURES = Path(__file__).parent / "fixtures" / "access"


def _block() -> dict[str, Any]:
    loaded = yaml.safe_load((FIXTURES / "company.yaml").read_text(encoding="utf-8"))
    block: dict[str, Any] = loaded["access"]
    return block


@pytest.fixture(scope="module")
def policy() -> Policy:
    return compile_policy(_block())


def _ctx(policy: Policy | PolicyError | None, who: str, **over: Any) -> AccessContext:
    """A request from *who* that satisfies every condition of the company store."""
    people: dict[str, dict[str, Any]] = {
        "ada": dict(principal_id="person:ada", kind=PrincipalKind.PERSON),
        "bram": dict(principal_id="person:bram", kind=PrincipalKind.PERSON),
        "cleo": dict(principal_id="person:cleo", kind=PrincipalKind.PERSON, groups=("staff",)),
        "dana": dict(principal_id="person:dana", kind=PrincipalKind.PERSON),
        "ci-bot": dict(principal_id="service:ci-bot", kind=PrincipalKind.SERVICE),
        "owner": dict(principal_id="person:tristan", kind=PrincipalKind.PERSON, is_owner=True),
        "zed": dict(principal_id="person:zed", kind=PrincipalKind.PERSON),
        "anonymous": dict(),
    }
    known = who not in ("zed", "anonymous")
    base: dict[str, Any] = dict(
        policy=policy,
        known=known,
        active=known,
        channel=Channel.CLI,
        host="desk",
        client_type="confidential",
        proof=IdentityProof.TOKEN_VERIFIED,
    )
    return AccessContext(**{**base, **people[who], **over})


# Expected outcome per (principal, store, right), derived by hand from
# tests/fixtures/access/company.yaml, never by calling decide:
#   company: group:staff read; person:bram read+propose (also on people);
#            service:ci-bot read+compile; owner read+propose+write+compile+approve
#            (also on people); operator (person:ada) manage-policy,
#            manage-identities, break-glass; anyone read.
#   people:  person:bram read+propose; owner steward. Nobody else.
_G = Reason.GRANTED
_N = Reason.NO_GRANT
_U = Reason.UNKNOWN_PRINCIPAL
MATRIX: list[tuple[str, str, str, bool, Reason]] = [
    # (who, store, right, allowed, reason)
    ("ada", "company", "read", True, _G),  # via anyone
    ("ada", "company", "write", False, _N),
    ("ada", "people", "read", False, _N),
    ("ada", "people", "write", False, _N),
    ("bram", "company", "read", True, _G),
    ("bram", "company", "write", False, _N),
    ("bram", "people", "read", True, _G),
    ("bram", "people", "write", False, _N),
    ("cleo", "company", "read", True, _G),  # group:staff reader
    ("cleo", "company", "write", False, _N),
    ("cleo", "people", "read", False, _N),
    ("cleo", "people", "write", False, _N),
    ("dana", "company", "read", True, _G),  # via anyone only
    ("dana", "company", "write", False, _N),
    ("dana", "people", "read", False, _N),
    ("dana", "people", "write", False, _N),
    ("ci-bot", "company", "read", True, _G),
    ("ci-bot", "company", "write", False, _N),
    ("ci-bot", "people", "read", False, _N),
    ("ci-bot", "people", "write", False, _N),
    ("owner", "company", "read", True, _G),
    ("owner", "company", "write", True, _G),
    ("owner", "people", "read", True, _G),
    ("owner", "people", "write", True, _G),
    ("zed", "company", "read", True, _G),  # unknown principal: anyone grants only
    ("zed", "company", "write", False, _U),
    ("zed", "people", "read", False, _U),
    ("zed", "people", "write", False, _U),
    ("anonymous", "company", "read", True, _G),
    ("anonymous", "company", "write", False, _U),
    ("anonymous", "people", "read", False, _U),
    ("anonymous", "people", "write", False, _U),
]


@pytest.mark.parametrize(("who", "store", "right", "allowed", "reason"), MATRIX)
def test_company_matrix(
    policy: Policy, who: str, store: str, right: str, allowed: bool, reason: Reason
) -> None:
    decision = decide(_ctx(policy, who), Right(right), f"store:{store}")
    assert (decision.allowed, decision.reason) == (allowed, reason)
    assert decision.policy_version == policy.version_hash
    assert (decision.grant is not None) == allowed


def test_matrix_covers_every_cell() -> None:
    cells = {(who, store, right) for who, store, right, _, _ in MATRIX}
    assert len(cells) == len(MATRIX) == 8 * 2 * 2


def test_loc_resource_maps_to_its_store(policy: Policy) -> None:
    assert decide(_ctx(policy, "bram"), Right.READ, "loc:stores/people").allowed
    assert not decide(_ctx(policy, "bram"), Right.WRITE, "loc:stores/people").allowed


# --- AC2: unknown and denied look the same -------------------------------------


@pytest.mark.parametrize(
    ("denied", "unknown"),
    [
        ("store:people", "store:nope"),
        ("loc:stores/people", "loc:stores/nope"),
        ("queue:anything", "bogus:thing"),
        ("policy", "store:"),
        ("principals", ""),
    ],
)
def test_unknown_and_denied_resource_are_identical_publicly(
    policy: Policy, denied: str, unknown: str
) -> None:
    ctx = _ctx(policy, "dana")
    a = decide(ctx, Right.WRITE, denied)
    b = decide(ctx, Right.WRITE, unknown)
    assert not a.allowed
    assert (a.allowed, a.public_reason, a.grant, a.policy_version) == (
        b.allowed,
        b.public_reason,
        b.grant,
        b.policy_version,
    )
    assert a.public_reason == "not-permitted"


def test_internal_reason_keeps_the_precise_code(policy: Policy) -> None:
    ctx = _ctx(policy, "dana")
    assert decide(ctx, Right.WRITE, "store:people").reason is Reason.NO_GRANT
    assert decide(ctx, Right.WRITE, "store:nope").reason is Reason.UNKNOWN_RESOURCE


def test_other_denials_are_not_collapsed(policy: Policy) -> None:
    d = decide(
        _ctx(policy, "bram", host="web-public", channel=Channel.HTTP), Right.READ, "store:company"
    )
    assert d.public_reason == "host-not-allowed"


# --- AC3: an agent never exceeds its person -------------------------------------


def _bots_policy() -> Policy:
    block = copy.deepcopy(_block())
    block["grants"].append({"to": "group:bots", "rights": ["read", "write"], "on": "company"})
    return compile_policy(block)


def _agent(
    policy: Policy, person: str, groups: tuple[str, ...] = ("bots",), **over: Any
) -> AccessContext:
    person_ctx = _ctx(policy, person)
    return _ctx(
        policy,
        "anonymous",
        principal_id="agent:notes",
        kind=PrincipalKind.AGENT,
        known=True,
        active=True,
        groups=groups,
        person_id=person_ctx.principal_id,
        person_groups=person_ctx.groups,
        person_is_owner=person_ctx.is_owner,
        **over,
    )


def test_agent_with_broader_grant_than_its_person_is_refused() -> None:
    policy = _bots_policy()
    d = decide(_agent(policy, "bram"), Right.WRITE, "store:company")
    assert (d.allowed, d.reason) == (False, Reason.AGENT_EXCEEDS_PERSON)


def test_agent_gets_what_both_hold() -> None:
    policy = _bots_policy()
    assert decide(_agent(policy, "bram"), Right.READ, "store:company").allowed
    assert decide(_agent(policy, "owner"), Right.WRITE, "store:company").allowed


def test_agent_inherits_its_persons_rights_with_no_grant_of_its_own(policy: Policy) -> None:
    ctx = _agent(policy, "bram", groups=())
    d = decide(ctx, Right.READ, "store:company")
    assert (d.allowed, d.reason) == (True, Reason.GRANTED)
    # bram is a contributor on people; an agent of bram holds that too
    assert decide(ctx, Right.PROPOSE, "store:people").allowed
    # but nothing bram lacks
    assert decide(ctx, Right.WRITE, "store:company").reason is Reason.NO_GRANT


def test_agent_of_bram_is_held_to_the_delegation_ceiling(policy: Policy) -> None:
    ctx = _agent(policy, "bram", groups=(), scopes=("read",))
    assert decide(ctx, Right.READ, "store:company").allowed
    d = decide(ctx, Right.PROPOSE, "store:company")
    assert (d.allowed, d.reason) == (False, Reason.DELEGATION_CEILING)


def test_agent_conditions_and_act_channel_still_apply(policy: Policy) -> None:
    assert (
        decide(
            _agent(policy, "bram", groups=(), host="web-public", channel=Channel.HTTP),
            Right.READ,
            "store:company",
        ).reason
        is Reason.HOST_NOT_ALLOWED
    )
    d = decide(
        _agent(policy, "owner", groups=(), channel=Channel.HTTP), Right.APPROVE, "store:company"
    )
    assert d.reason is Reason.ACT_CHANNEL


def test_agent_unknown_and_denied_resource_look_the_same(policy: Policy) -> None:
    ctx = _agent(policy, "dana", groups=())
    a = decide(ctx, Right.WRITE, "store:people")
    b = decide(ctx, Right.WRITE, "store:nope")
    assert a.public_reason == b.public_reason == "not-permitted"
    assert (a.allowed, a.grant, a.policy_version) == (b.allowed, b.grant, b.policy_version)


def test_agent_of_an_unknown_person_is_refused(policy: Policy) -> None:
    d = decide(replace(_agent(policy, "bram"), person_known=False), Right.READ, "store:company")
    assert not d.allowed


def test_agent_never_exceeds_its_person() -> None:
    policy = _bots_policy()
    for person in ("ada", "bram", "cleo", "dana", "ci-bot", "owner"):
        for store in ("company", "people", "ghost"):
            for right in Right:
                for channel in Channel:
                    agent = decide(_agent(policy, person, channel=channel), right, f"store:{store}")
                    human = decide(_ctx(policy, person, channel=channel), right, f"store:{store}")
                    assert not agent.allowed or human.allowed, (person, store, right, channel)


def test_agent_of_an_inactive_person_is_refused() -> None:
    policy = _bots_policy()
    d = decide(replace(_agent(policy, "owner"), person_active=False), Right.READ, "store:company")
    assert d.reason is Reason.PRINCIPAL_INACTIVE


# --- AC4: acts need a local channel ---------------------------------------------


@pytest.mark.parametrize("channel", [c for c in Channel if c not in LOCAL_CHANNELS])
@pytest.mark.parametrize(
    ("who", "right"),
    [("owner", "approve"), ("ada", "manage-policy"), ("ada", "break-glass")],
)
def test_act_over_non_local_channel_is_refused(
    policy: Policy, channel: Channel, who: str, right: str
) -> None:
    d = decide(_ctx(policy, who, channel=channel), Right(right), "store:company")
    assert (d.allowed, d.reason) == (False, Reason.ACT_CHANNEL)


def test_http_is_not_a_local_channel() -> None:
    assert Channel.HTTP not in LOCAL_CHANNELS
    assert LOCAL_CHANNELS == {Channel.CLI, Channel.STDIO, Channel.HAND_EDIT, Channel.SCHEDULED}


@pytest.mark.parametrize("channel", sorted(LOCAL_CHANNELS, key=str))
def test_act_over_local_channel_is_allowed(policy: Policy, channel: Channel) -> None:
    assert decide(_ctx(policy, "owner", channel=channel), Right.APPROVE, "store:company").allowed
    assert decide(
        _ctx(policy, "ada", channel=channel), Right.MANAGE_POLICY, "store:company"
    ).allowed


def test_non_act_is_allowed_over_http(policy: Policy) -> None:
    assert decide(_ctx(policy, "bram", channel=Channel.HTTP), Right.READ, "store:company").allowed


# --- AC5: an invalid policy narrows ----------------------------------------------


def _invalid() -> PolicyError:
    block = _block()
    block["version"] = 99
    with pytest.raises(PolicyError) as info:
        compile_policy(block)
    return info.value


@pytest.mark.parametrize("right", ["read", "manage-policy"])
def test_invalid_policy_owner_keeps_read_and_manage_policy(right: str) -> None:
    d = decide(_ctx(_invalid(), "owner"), Right(right), "store:company")
    assert d.allowed
    assert d.policy_version is None


@pytest.mark.parametrize(
    "right", [r.value for r in Right if r not in (Right.READ, Right.MANAGE_POLICY)]
)
def test_invalid_policy_owner_loses_everything_else(right: str) -> None:
    d = decide(_ctx(_invalid(), "owner"), Right(right), "store:company")
    assert (d.allowed, d.reason) == (False, Reason.POLICY_INVALID)


@pytest.mark.parametrize("who", ["ada", "bram", "ci-bot", "anonymous"])
@pytest.mark.parametrize("right", ["read", "manage-policy"])
def test_invalid_policy_denies_everyone_else(who: str, right: str) -> None:
    d = decide(_ctx(_invalid(), who), Right(right), "store:company")
    assert (d.allowed, d.reason) == (False, Reason.POLICY_INVALID)


def test_invalid_policy_manage_policy_still_needs_a_local_channel() -> None:
    d = decide(_ctx(_invalid(), "owner", channel=Channel.HTTP), Right.MANAGE_POLICY, "policy")
    assert d.reason is Reason.ACT_CHANNEL


def test_no_policy_denies_everyone() -> None:
    d = decide(_ctx(None, "owner"), Right.READ, "store:company")
    assert (d.allowed, d.reason) == (False, Reason.NO_POLICY)


def test_single_owner_policy_owner_keeps_everything_else_has_nothing() -> None:
    single = Policy.single_owner()
    assert decide(_ctx(single, "owner"), Right.WRITE, "store:notes").allowed
    assert decide(_ctx(single, "owner"), Right.MANAGE_POLICY, "policy").allowed
    assert decide(_ctx(single, "owner", channel=Channel.HTTP), Right.ERASE, "policy").reason is (
        Reason.ACT_CHANNEL
    )
    assert decide(_ctx(single, "bram"), Right.READ, "store:notes").public_reason == "not-permitted"
    assert decide(_ctx(single, "owner"), Right.READ, "nonsense").reason is Reason.UNKNOWN_RESOURCE


# --- principal, directory, ceiling, conditions ------------------------------------


def test_inactive_principal_is_denied_even_with_an_anyone_grant(policy: Policy) -> None:
    d = decide(_ctx(policy, "bram", active=False), Right.READ, "store:company")
    assert d.reason is Reason.PRINCIPAL_INACTIVE


def test_unavailable_directory_fails_closed_where_a_group_grant_matters(policy: Policy) -> None:
    d = decide(_ctx(policy, "cleo", groups=None), Right.READ, "store:company")
    assert (d.allowed, d.reason) == (False, Reason.DIRECTORY_UNAVAILABLE)
    # no group grant on people: the directory cannot change the answer
    d = decide(_ctx(policy, "bram", groups=None), Right.READ, "store:people")
    assert d.allowed


def test_delegation_ceiling(policy: Policy) -> None:
    ok = decide(_ctx(policy, "bram", scopes=("read",)), Right.READ, "store:company")
    assert ok.allowed
    d = decide(_ctx(policy, "bram", scopes=("read",)), Right.PROPOSE, "store:company")
    assert (d.allowed, d.reason) == (False, Reason.DELEGATION_CEILING)
    assert decide(_ctx(policy, "bram", scopes=()), Right.READ, "store:company").reason is (
        Reason.DELEGATION_CEILING
    )


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"host": "web-public"}, Reason.HOST_NOT_ALLOWED),
        ({"host": None}, Reason.HOST_NOT_ALLOWED),
        ({"client_type": "public"}, Reason.CLIENT_TYPE),
        ({"client_type": None}, Reason.CLIENT_TYPE),
        ({"proof": IdentityProof.LOCAL_ACCOUNT}, Reason.IDENTITY_TOO_WEAK),
        ({"proof": IdentityProof.NONE}, Reason.IDENTITY_TOO_WEAK),
    ],
)
def test_company_store_conditions(policy: Policy, over: dict[str, Any], reason: Reason) -> None:
    if reason in (Reason.HOST_NOT_ALLOWED, Reason.CLIENT_TYPE):
        over = {"channel": Channel.HTTP, **over}  # host conditions apply over HTTP
    d = decide(_ctx(policy, "bram", **over), Right.READ, "store:company")
    assert (d.allowed, d.reason) == (False, reason)


def test_key_signed_satisfies_token_verified(policy: Policy) -> None:
    ctx = _ctx(policy, "bram", proof=IdentityProof.KEY_SIGNED)
    assert decide(ctx, Right.READ, "store:company").allowed


def test_people_store_has_weaker_conditions(policy: Policy) -> None:
    ctx = _ctx(
        policy, "bram", host="web-public", client_type=None, proof=IdentityProof.LOCAL_ACCOUNT
    )
    assert decide(ctx, Right.READ, "store:people").allowed
    weak = _ctx(policy, "bram", proof=IdentityProof.DECLARED)
    assert decide(weak, Right.READ, "store:people").reason is Reason.IDENTITY_TOO_WEAK


# --- purity and facade -------------------------------------------------------------


def test_decide_is_pure_and_returns_a_frozen_decision(policy: Policy) -> None:
    ctx = _ctx(policy, "bram")
    first = decide(ctx, Right.READ, "store:company")
    assert decide(ctx, Right.READ, "store:company") == first
    with pytest.raises(AttributeError):
        first.allowed = False  # type: ignore[misc]


def test_facade_exports() -> None:
    import importlib
    import sys

    before = access.decide
    assert before is decide
    importlib.import_module("athenaeum.access.decision")
    assert "athenaeum.access.decision" in sys.modules
    assert access.decide is decide  # importing the submodule does not shadow it
    assert access.Decision is Decision
    assert access.AccessContext is AccessContext
    assert {"decide", "Decision", "AccessContext", "can"} <= set(access.__all__)
    assert access.decide(_ctx(Policy.single_owner(), "owner"), Right.READ, "store:x").allowed
