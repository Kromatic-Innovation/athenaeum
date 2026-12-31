# SPDX-License-Identifier: Apache-2.0
"""Acts go through the access module, from local channels only (athenaeum#3295).

An act (approve, manage-policy, ...) is accepted when the actor holds the right
and the channel is ``cli``, ``stdio``, ``hand-edit`` or ``scheduled``; never over
HTTP. Covers: each channel, HTTP never listing or accepting an act under any
profile or audience, scheduled ingestion attributing to the recorded actor, the
librarian alone never authorising an answer, a synced edit attributed to the
signing installation (unsigned quarantined), the ``approval`` policy value, and
the single-user install keeping today's answers.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access
from athenaeum.access import acts, install_key
from athenaeum.access.policy import PolicyError, compile_policy
from athenaeum.access.vocab import Channel, IdentityProof, Reason, Right
from athenaeum.decision_answers import (
    apply_decision_answers,
    current_fingerprints,
    write_decision_answer,
)
from athenaeum.remote_policy import ACT_TOOLS, REMOTE_PROFILE, build_remote_policy
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import local
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
from tests.store_support import queue_store
from tests.test_decision_answers import _write_question_block

MAIN = DEFAULT_ADAPTER_NAME
ACT_TOOL_NAMES = ("resolve_question", "resolve_merge", "review_audit_item", "set_capture_rule")


def _policy(grants: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "version": 2,
        "operator": "person:ada",
        "stores": {"main": {"location": MAIN}},
        "grants": grants
        if grants is not None
        else [
            {"to": "anyone", "rights": ["read"], "on": "main"},
            {
                "to": "owner",
                "rights": ["read", "compile", "approve", "manage-policy"],
                "on": "main",
            },
        ],
    }
    block.update(extra)
    return {"storage": {"history": "none"}, "access": block}


SINGLE_USER: dict[str, Any] = {"storage": {"history": "none"}}


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    local._reset_store_locations()
    yield
    local._reset_store_locations()


def _verdict(
    name: str, caller: RequestContext, config: dict[str, Any], root: Path, open_test_store: Any
) -> Any:
    return acts.authorize(name, caller, config=config, store=open_test_store(root))


# -- the registry ------------------------------------------------------------------


def test_registry_maps_each_tool_to_its_right() -> None:
    assert acts.ACTS["resolve_question"].right is Right.APPROVE
    assert acts.ACTS["resolve_merge"].right is Right.APPROVE
    assert acts.ACTS["review_audit_item"].right is Right.APPROVE
    assert acts.ACTS["set_capture_rule"].right is Right.MANAGE_POLICY
    assert set(acts.TOOL_ACTS) | acts.PROPOSAL_ONLY_OVER_HTTP == set(ACT_TOOL_NAMES)
    assert acts.PROPOSAL_ONLY_OVER_HTTP == {"set_capture_rule"}
    assert all(a.right in Right.ACTS for a in acts.ACTS.values())


def test_the_http_tool_list_mirrors_the_registry() -> None:
    assert ACT_TOOLS == acts.TOOL_ACTS
    assert not any(acts.serves_over_http(name) for name in acts.TOOL_ACTS)
    assert acts.serves_over_http("recall")


def test_acts_is_a_module_not_a_facade_function() -> None:
    import types

    assert isinstance(access.acts, types.ModuleType)
    assert "acts" in access.__all__


# -- each channel -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("builder", "channel"),
    [
        (access.context.cli, Channel.CLI),
        (lambda: access.context.stdio("client-a"), Channel.STDIO),
        (access.context.hand_edit, Channel.HAND_EDIT),
    ],
)
def test_a_local_channel_is_accepted_for_the_operator(
    tmp_path: Path, builder: Any, channel: Channel, open_test_store: Any
) -> None:
    for config in (SINGLE_USER, _policy()):
        v = _verdict(
            "resolve_question", builder(), config, tmp_path, open_test_store=open_test_store
        )
        assert v.allowed, (config, v)
        assert v.channel == channel.value


def test_the_scheduled_channel_is_accepted_for_a_recorded_actor(
    tmp_path: Path, open_test_store: Any
) -> None:
    # The scheduled route checks the recorded actor's right (the operator here).
    v = acts.authorize_recorded(
        "ingest-answers",
        {"id": "person:ada", "kind": "person", "proof": "local-account", "channel": "cli"},
        config=_policy(),
        store=open_test_store(tmp_path),
    )
    assert v.allowed and v.channel == Channel.SCHEDULED.value


@pytest.mark.parametrize("channel", [Channel.HTTP, Channel.FILE_DROP, Channel.ARRIVAL])
def test_a_non_local_channel_is_refused_even_for_the_operator(
    tmp_path: Path, channel: Channel, open_test_store: Any
) -> None:
    caller = RequestContext(
        principal="system:cli",
        transport="system",
        kind="person",
        channel=channel.value,
        proof=IdentityProof.LOCAL_ACCOUNT.value,
    )
    for config in (SINGLE_USER, _policy()):
        v = _verdict("resolve_question", caller, config, tmp_path, open_test_store=open_test_store)
        assert not v.allowed
        assert v.reason is Reason.ACT_CHANNEL


def test_manage_policy_follows_the_same_rule(tmp_path: Path, open_test_store: Any) -> None:
    assert _verdict(
        "set_capture_rule",
        access.context.cli(),
        _policy(),
        tmp_path,
        open_test_store=open_test_store,
    ).allowed
    no_policy_right = _policy(
        [{"to": "owner", "rights": ["read", "approve"], "on": "main"}],
    )
    assert not _verdict(
        "set_capture_rule",
        access.context.cli(),
        no_policy_right,
        tmp_path,
        open_test_store=open_test_store,
    ).allowed
    assert _verdict(
        "resolve_question",
        access.context.cli(),
        no_policy_right,
        tmp_path,
        open_test_store=open_test_store,
    ).allowed


def test_an_unregistered_act_is_refused(tmp_path: Path, open_test_store: Any) -> None:
    assert not _verdict(
        "erase-everything",
        access.context.cli(),
        SINGLE_USER,
        tmp_path,
        open_test_store=open_test_store,
    ).allowed


# -- HTTP never lists or accepts an act ----------------------------------------------


def _tool_names(server: Any) -> set[str]:
    async def _list() -> set[str]:
        return {t.name for t in await server.list_tools()}

    return asyncio.run(_list())


def _store_of(root: Path) -> Any:
    """The open store over *root* (the ``store`` fixture's, or one opened for it)."""
    from athenaeum import storage

    return storage.facade_for(root, {"storage": {"history": "none"}})


def _server(kb: Path, **kw: Any) -> Any:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    return create_server(_store_of(kb), **kw)


@pytest.fixture
def kb(tmp_path: Path, store: Any) -> Path:
    (tmp_path / "wiki").mkdir(exist_ok=True)
    (tmp_path / "raw").mkdir(exist_ok=True)
    return tmp_path


@pytest.mark.parametrize("profile", [None, REMOTE_PROFILE])
@pytest.mark.parametrize("config", [None, _policy()])
def test_an_http_process_never_lists_an_act(
    kb: Path, profile: str | None, config: dict[str, Any] | None
) -> None:
    policy = build_remote_policy(profile=profile) if profile else None
    server = _server(kb, transport="http", remote_policy=policy, config=config)
    served = _tool_names(server)
    assert served, "the server serves tools"
    assert not served & ACT_TOOLS
    # set_capture_rule is no act over HTTP: it only files a proposal (test below)
    # With grants, it is listed only when some grant carries `propose` (none here).
    assert ("set_capture_rule" in served) == (
        config is None and (profile is None or profile == REMOTE_PROFILE)
    )


def test_an_http_process_with_no_pins_does_not_list_the_owner_only_tools(kb: Path) -> None:
    assert not _tool_names(_server(kb, transport="http")) & ACT_TOOLS


@pytest.mark.parametrize("config", [None, _policy()])
def test_set_capture_rule_over_http_only_files_a_proposal(
    kb: Path, config: dict[str, Any] | None
) -> None:
    from athenaeum.relevance_policy import POLICY_FILENAME
    from athenaeum.relevance_policy_edit import list_pending_proposals, read_audit

    schema = kb / "wiki" / "_schema"
    schema.mkdir()
    (schema / "tags.md").write_text("| Tag | Use |\n|---|---|\n| personal | x |\n")
    (schema / "types.md").write_text("| Type | Use |\n|---|---|\n| person | x |\n")
    if config is not None:
        # Listed over HTTP only when some grant could let a caller propose.
        config = _policy(
            [
                {"to": "anyone", "rights": ["read", "propose"], "on": "main"},
                {
                    "to": "owner",
                    "rights": ["read", "compile", "approve", "manage-policy"],
                    "on": "main",
                },
            ]
        )
    server = _server(kb, transport="http", config=config)

    async def _run() -> Any:
        return (await server.get_tool("set_capture_rule")).fn(verdict="never", tag="personal")

    out = asyncio.run(_run())
    assert out["ok"] and out["mode"] == "proposed"
    assert not (schema / POLICY_FILENAME).exists(), "no rule was applied"
    assert read_audit(_store_of(kb)) == []
    (pending,) = list_pending_proposals(_store_of(kb))
    assert out["proposal_id"] is None and pending["rule"] == out["rule"]


def test_set_capture_rule_over_stdio_is_the_manage_policy_act(tmp_path: Path) -> None:
    from athenaeum.relevance_policy import POLICY_FILENAME

    def _call(name: str, config: dict[str, Any]) -> tuple[Any, Path]:
        root = tmp_path / name
        (root / "raw").mkdir(parents=True)
        schema = root / "wiki" / "_schema"
        schema.mkdir(parents=True)
        (schema / "tags.md").write_text("| Tag | Use |\n|---|---|\n| personal | x |\n")
        (schema / "types.md").write_text("| Type | Use |\n|---|---|\n| person | x |\n")
        local._reset_store_locations()
        with acting_as(access.context.cli()):
            server = _server(root, config=config)

        async def _run() -> Any:
            return (await server.get_tool("set_capture_rule")).fn(verdict="never", tag="personal")

        with acting_as(access.context.stdio("c")):
            return asyncio.run(_run()), schema / POLICY_FILENAME

    no_right = _policy([{"to": "owner", "rights": ["read", "approve"], "on": "main"}])
    refused, refused_file = _call("a", no_right)
    assert refused["ok"] is False and refused["error_code"] == "forbidden"
    assert not refused_file.exists()
    applied, applied_file = _call("b", _policy())
    assert applied["ok"] and applied["mode"] == "applied"
    assert applied_file.exists()


def test_stdio_still_lists_every_act(kb: Path) -> None:
    assert _tool_names(_server(kb)) >= set(ACT_TOOL_NAMES)


@pytest.mark.parametrize("config", [SINGLE_USER, _policy()])
def test_an_http_caller_is_never_accepted_for_an_act(
    tmp_path: Path, config: dict[str, Any], open_test_store: Any
) -> None:
    for scopes in (None, ["approve", "manage-policy"]):
        for person in (None, ("owner",), ("person:ada",), ("idp", "ada")):
            for verified in (True, False):
                caller = access.context.http(person, "client-1", scopes=scopes, verified=verified)
                for name in acts.ACTS:
                    v = _verdict(name, caller, config, tmp_path, open_test_store=open_test_store)
                    assert not v.allowed, (name, person, scopes, verified)


def test_an_http_operator_with_every_grant_is_still_refused(
    tmp_path: Path, open_test_store: Any
) -> None:
    config = _policy([{"to": "everyone", "rights": [r.value for r in Right], "on": "main"}])
    principals = tmp_path / "principals.yaml"
    principals.write_text(
        "version: 2\npeople:\n  - id: person:ada\n    label: Ada\n    identities:\n"
        "      - {iss: https://idp.example.org, sub: u-1}\n"
    )
    caller = access.context.http(("https://idp.example.org", "u-1"), "client-1")
    v = _verdict("resolve_question", caller, config, tmp_path, open_test_store=open_test_store)
    assert not v.allowed


def test_a_tool_call_from_an_http_caller_is_refused(kb: Path) -> None:
    server = _server(kb)  # a stdio-style server, driven by an HTTP-channel caller
    caller = access.context.http(("owner",), "client-1")

    async def _run() -> Any:
        return (await server.get_tool("resolve_question")).fn(id="x", answer="y")

    with acting_as(caller):
        out = asyncio.run(_run())
    assert out["ok"] is False and out["error_code"] == "forbidden"


# -- stdio attributes the agent, on behalf of the owner, at `declared` -----------------


def _queue(kb: Path) -> str:
    return _write_question_block(kb / "wiki" / "_pending_questions.md")


def _first_question_id(kb: Path) -> str:
    from athenaeum.answers import parse_pending_questions

    return parse_pending_questions(kb / "wiki" / "_pending_questions.md")[0].id


AGENT_AT_DECLARED = {
    "id": "agent:owner/my-client",
    "kind": "agent",
    "proof": "declared",
    "channel": "stdio",
    "on_behalf_of": "person:ada",
}


def _seed_merge(kb: Path) -> str:
    from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

    sources = []
    for name in ("a", "b"):
        src = kb / f"feedback_{name}.md"
        src.write_text(f"---\nname: {name}\ntype: feedback\n---\nbody\n", encoding="utf-8")
        sources.append(str(src))
    merges = kb / "wiki" / "_pending_merges.md"
    write_pending_merge(
        merges, store=queue_store(merges),
        merge_target_name="merged",
        sources=sources,
        rationale="r",
        draft_merged_body="body",
        confidence=0.9,
    )
    return parse_pending_merges(merges)[0].id


@pytest.mark.parametrize("tool", ["resolve_question", "resolve_merge", "review_audit_item"])
def test_stdio_records_the_agent_on_behalf_of_the_owner_at_declared(
    kb: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    server = _server(kb, config=_policy())
    if tool == "resolve_question":
        _queue(kb)
        kwargs: dict[str, Any] = {"id": _first_question_id(kb), "answer": "yes"}
    elif tool == "resolve_merge":
        kwargs = {"id": _seed_merge(kb), "decision": "approve"}
    else:
        import athenaeum.audit_settings as _audit_settings
        import athenaeum.decision_answers as _da

        monkeypatch.setattr(
            _audit_settings, "resolve_reasoning_tier_any_screen_enabled", lambda _c: True
        )
        monkeypatch.setattr(_da, "preflight_audit", lambda *_a, **_k: (True, None, ""))
        kwargs = {"id": "audit-1", "human_verdict": "confirm"}

    async def _run() -> Any:
        return (await server.get_tool(tool)).fn(apply="deferred", **kwargs)

    with acting_as(access.context.stdio("my-client")):
        out = asyncio.run(_run())
    assert out["ok"] is True, out
    (path,) = sorted((kb / "raw" / "answers").glob("*.md"))
    from athenaeum.models import parse_frontmatter

    meta, _ = parse_frontmatter(path.read_text())
    assert meta["acted_by"] == AGENT_AT_DECLARED


def test_a_single_user_stdio_answer_is_unchanged(kb: Path) -> None:
    server = _server(kb)
    _queue(kb)
    qid = _first_question_id(kb)

    async def _run() -> Any:
        return (await server.get_tool("resolve_question")).fn(
            id=qid, answer="yes", apply="deferred"
        )

    out = asyncio.run(_run())
    assert out["ok"] is True, out
    (path,) = sorted((kb / "raw" / "answers").glob("*.md"))
    assert "acted_by" not in path.read_text()


def test_stdio_without_the_right_is_refused(kb: Path) -> None:
    config = _policy([{"to": "owner", "rights": ["read"], "on": "main"}])
    server = _server(kb, config=config)
    _queue(kb)
    qid = _first_question_id(kb)

    async def _run() -> Any:
        return (await server.get_tool("resolve_question")).fn(
            id=qid, answer="yes", apply="deferred"
        )

    with acting_as(access.context.stdio("my-client")):
        out = asyncio.run(_run())
    assert out["ok"] is False and out["error_code"] == "forbidden"
    assert not list((kb / "raw" / "answers").glob("*.md"))


# -- the CLI records the operator at local-account ---------------------------------------


def _cli_answer(kb: Path, config: dict[str, Any], qid: str, monkeypatch: Any) -> int:
    import argparse

    from athenaeum import _cmd_decisions

    monkeypatch.setattr(_cmd_decisions, "load_config", lambda _root: config)
    monkeypatch.setattr(_cmd_decisions, "_resolve_knowledge_root", lambda _args: kb)
    args = argparse.Namespace(
        id=qid,
        type="question",
        answer=json.dumps({"verdict": "yes"}),
        json=True,
        apply="deferred",
        path=str(kb),
    )
    return _cmd_decisions._cmd_answer(args)


def test_the_cli_records_the_operator_at_local_account(
    kb: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _queue(kb)
    qid = _first_question_id(kb)
    assert _cli_answer(kb, _policy(), qid, monkeypatch) == 0
    (path,) = sorted((kb / "raw" / "answers").glob("*.md"))
    from athenaeum.models import parse_frontmatter

    meta, _ = parse_frontmatter(path.read_text())
    assert meta["acted_by"]["id"] == "person:ada"
    assert meta["acted_by"]["proof"] == "local-account"
    assert meta["acted_by"]["channel"] == "cli"


def test_the_cli_is_refused_when_the_operator_lacks_approve(
    kb: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _queue(kb)
    qid = _first_question_id(kb)
    config = _policy([{"to": "owner", "rights": ["read"], "on": "main"}])
    assert _cli_answer(kb, config, qid, monkeypatch) != 0
    assert not list((kb / "raw" / "answers").glob("*.md"))


def test_a_single_user_cli_answer_carries_no_attribution(
    kb: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _queue(kb)
    qid = _first_question_id(kb)
    assert _cli_answer(kb, SINGLE_USER, qid, monkeypatch) == 0
    (path,) = sorted((kb / "raw" / "answers").glob("*.md"))
    assert "acted_by" not in path.read_text()


# -- scheduled ingestion attributes to the recorded actor ---------------------------------


def _write_answer(kb: Path, qid: str, acted_by: dict[str, str] | None) -> Path:
    return write_decision_answer(
        _store_of(kb),
        decision_id=qid,
        decision_type="question",
        verdict="yes",
        actor="unattributed",
        shown_fingerprint=min(current_fingerprints(_store_of(kb), "question", qid), default=""),
        acted_by=acted_by,
    )


def test_ingestion_applies_an_answer_whose_recorded_actor_holds_approve(kb: Path) -> None:
    config = _policy()
    _queue(kb)
    qid = _first_question_id(kb)
    _write_answer(
        kb,
        qid,
        {
            "id": "agent:owner/c",
            "kind": "agent",
            "proof": "declared",
            "channel": "stdio",
            "on_behalf_of": "person:ada",
        },
    )
    report = apply_decision_answers(_store_of(kb), config=config)
    assert [o.applied for o in report.outcomes] == [True], report.outcomes


def test_ingestion_refuses_an_answer_whose_recorded_actor_lacks_approve(kb: Path) -> None:
    config = _policy()
    _queue(kb)
    qid = _first_question_id(kb)
    _write_answer(
        kb, qid, {"id": "person:mallory", "kind": "person", "proof": "declared", "channel": "cli"}
    )
    report = apply_decision_answers(_store_of(kb), config=config)
    (outcome,) = report.outcomes
    assert not outcome.applied and outcome.error_code == "act_not_permitted"


def test_ingestion_refuses_an_actor_that_recorded_an_http_channel(kb: Path) -> None:
    config = _policy()
    _queue(kb)
    qid = _first_question_id(kb)
    _write_answer(
        kb, qid, {"id": "person:ada", "kind": "person", "proof": "local-account", "channel": "http"}
    )
    report = apply_decision_answers(_store_of(kb), config=config)
    (outcome,) = report.outcomes
    assert not outcome.applied and outcome.error_code == "act_not_permitted"


def test_an_answer_with_no_recorded_actor_is_the_operators_hand_edit(kb: Path) -> None:
    config = _policy()
    _queue(kb)
    qid = _first_question_id(kb)
    _write_answer(kb, qid, None)
    report = apply_decision_answers(_store_of(kb), config=config)
    assert [o.applied for o in report.outcomes] == [True]
    # ... and is refused where the operator holds no approve.
    _queue(kb)
    qid = _first_question_id(kb)
    for stale in (kb / "raw" / "answers").glob("*.md"):
        stale.unlink()
    _write_answer(kb, qid, None)
    poor = _policy([{"to": "owner", "rights": ["read"], "on": "main"}])
    report = apply_decision_answers(_store_of(kb), config=poor)
    assert [o.error_code for o in report.outcomes] == ["act_not_permitted"]


def test_a_single_user_ingestion_is_not_asked(kb: Path) -> None:
    _queue(kb)
    qid = _first_question_id(kb)
    _write_answer(kb, qid, None)
    report = apply_decision_answers(_store_of(kb), config=SINGLE_USER)
    assert [o.applied for o in report.outcomes] == [True]


# -- the librarian alone cannot authorise an answer -------------------------------------


@pytest.mark.parametrize("grantee", ["owner", "everyone", "anyone", "service:librarian"])
def test_the_librarian_never_holds_approve(
    tmp_path: Path, grantee: str, open_test_store: Any
) -> None:
    config = _policy([{"to": grantee, "rights": ["read", "approve"], "on": "main"}])
    scheduled = access.context.scheduled()
    v = _verdict("resolve_question", scheduled, config, tmp_path, open_test_store=open_test_store)
    assert not v.allowed
    assert v.kind == "librarian"
    # the operator, under the same grants, does hold it (so it is the librarian that is refused)
    if grantee in ("owner", "everyone", "anyone"):
        assert _verdict(
            "resolve_question",
            access.context.cli(),
            config,
            tmp_path,
            open_test_store=open_test_store,
        ).allowed


def test_a_librarian_grant_does_not_authorise_an_unknown_actors_answer(kb: Path) -> None:
    config = _policy(
        [
            {"to": "service:librarian", "rights": ["read", "approve"], "on": "main"},
            {"to": "owner", "rights": ["read"], "on": "main"},
        ]
    )
    _queue(kb)
    qid = _first_question_id(kb)
    _write_answer(kb, qid, None)  # the operator holds no approve; the librarian's grant is moot
    report = apply_decision_answers(_store_of(kb), config=config)
    assert [o.error_code for o in report.outcomes] == ["act_not_permitted"]


def test_a_decision_is_logged_for_the_recorded_actor(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, open_test_store: Any
) -> None:
    cache = tmp_path_factory.mktemp("cache")  # outside the store root
    ok = acts.authorize_recorded(
        "ingest-answers",
        {"id": "person:mallory", "kind": "person", "channel": "cli"},
        config=_policy(),
        store=open_test_store(tmp_path),
        cache_dir=cache,
    )
    assert not ok.allowed
    led = local.ledger("access_decision_log", cache_dir=cache, key="main")
    rows = list(led.iter_reversed())
    assert rows and rows[0]["right"] == "approve" and rows[0]["outcome"] == "denied"


# -- checkbox approval (hand edits of a queue sidecar) --------------------------------------


def _checked_merge_sidecar(kb: Path) -> Path:
    from athenaeum.pending_merges import write_pending_merge

    path = kb / "wiki" / "_pending_merges.md"
    sources = []
    for name in ("a", "b"):
        src = kb / f"feedback_{name}.md"
        src.write_text(f"---\nname: {name}\ntype: feedback\n---\nbody\n", encoding="utf-8")
        sources.append(str(src))
    path.unlink(missing_ok=True)
    write_pending_merge(
        path, store=queue_store(path),
        merge_target_name="merged",
        sources=sources,
        rationale="r",
        draft_merged_body="body",
        confidence=0.9,
    )
    path.write_text(path.read_text().replace("- [ ]", "- [x]", 1))
    return path


def test_a_hand_edited_merge_checkbox_is_the_operators_and_needs_approve(
    kb: Path, store: Any
) -> None:
    from athenaeum.pending_merges import ingest_resolved_merges

    path = _checked_merge_sidecar(kb)
    poor = _policy([{"to": "owner", "rights": ["read"], "on": "main"}])
    before = path.read_text()
    assert ingest_resolved_merges(path, store=store, config=poor) == 0
    assert path.read_text() == before, "nothing is archived or compacted"


def test_a_hand_edited_question_checkbox_needs_the_operators_approve(kb: Path) -> None:
    from athenaeum.answer_ingest import ingest_answers

    pending = kb / "wiki" / "_pending_questions.md"
    _queue(kb)
    pending.write_text(pending.read_text().replace("- [ ]", "- [x]", 1) + "\n**Answer**: yes\n")
    before = pending.read_text()
    poor = _policy([{"to": "owner", "rights": ["read"], "on": "main"}])
    assert ingest_answers(pending, _store_of(kb), config=poor) == 0
    assert pending.read_text() == before


def test_single_user_checkbox_approval_behaves_as_before(kb: Path, store: Any) -> None:
    from athenaeum.pending_merges import ingest_resolved_merges

    path = _checked_merge_sidecar(kb)
    assert ingest_resolved_merges(path, store=store, config=SINGLE_USER) == ingest_resolved_merges(
        _checked_merge_sidecar(kb), store=store
    )


# -- an edit that arrived by sync ----------------------------------------------------------


def _signed(tmp_path: Path, payload: bytes) -> tuple[str, bytes, bytes]:
    cache = tmp_path / "install-cache"
    _, fingerprint = install_key.installation_id(cache)
    return fingerprint, install_key.public_key(cache), install_key.sign(payload, cache)


def _registry_config(tmp_path: Path, fingerprint: str, person: str = "ada") -> dict[str, Any]:
    principals = tmp_path / "principals.yaml"
    principals.write_text(
        "version: 2\n"
        f"people:\n  - id: {person}\n    label: Someone\n"
        "installations:\n"
        f'  - fingerprint: "{fingerprint}"\n    label: laptop\n    person: {person}\n'
        f"    accepted_by: {person}\n    valid_from: 2026-01-01T00:00:00Z\n"
    )
    config = _policy(
        [{"to": f"person:{person}", "rights": ["read", "approve"], "on": "main"}],
        operator="person:ada",
    )
    return config


def test_a_signed_synced_edit_is_attributed_to_the_signing_installation(
    tmp_path: Path, open_test_store: Any
) -> None:
    payload = b"- [x] approve"
    fingerprint, pub, sig = _signed(tmp_path, payload)
    config = _registry_config(tmp_path, fingerprint)
    edit = acts.attribute_synced_edit(
        payload,
        fingerprint=fingerprint,
        public_key=pub,
        signature=sig,
        config=config,
        store=open_test_store(tmp_path),
    )
    assert not edit.quarantined
    assert edit.actor == {
        "id": "ada",
        "kind": "person",
        "proof": "key-signed",
        "channel": "hand-edit",
        "installation": fingerprint,
    }
    config["access"]["grants"] = [{"to": "owner", "rights": ["read", "approve"], "on": "main"}]
    config["access"]["operator"] = "person:root"
    assert not acts.edit_permitted(
        "ingest-answers", edit, config=config, store=open_test_store(tmp_path)
    ), "ada's right is checked, and ada holds no grant under this policy"


def test_a_signed_synced_edit_by_a_person_with_approve_is_applied(
    tmp_path: Path, open_test_store: Any
) -> None:
    payload = b"- [x] approve"
    fingerprint, pub, sig = _signed(tmp_path, payload)
    config = _registry_config(tmp_path, fingerprint)
    # the registry's person id doubles as the grantee, so ada holds approve
    edit = acts.attribute_synced_edit(
        payload,
        fingerprint=fingerprint,
        public_key=pub,
        signature=sig,
        config=config,
        store=open_test_store(tmp_path),
    )
    assert edit.actor is not None and edit.actor["id"] == "ada"
    # `operator` is someone else here; ada's own grant is what authorises her signed edit
    config["access"]["operator"] = "person:root"
    assert acts.edit_permitted(
        "ingest-answers", edit, config=config, store=open_test_store(tmp_path)
    )


@pytest.mark.parametrize("case", ["unsigned", "tampered", "unknown-installation"])
def test_an_unsigned_or_unverifiable_synced_edit_is_quarantined(
    tmp_path: Path, case: str, open_test_store: Any
) -> None:
    payload = b"- [x] approve"
    fingerprint, pub, sig = _signed(tmp_path, payload)
    config = _registry_config(tmp_path, fingerprint)
    kwargs: dict[str, Any] = {
        "fingerprint": fingerprint,
        "public_key": pub,
        "signature": sig,
    }
    if case == "unsigned":
        kwargs.update(fingerprint=None, public_key=None, signature=None)
    elif case == "tampered":
        payload = b"- [x] approve (changed)"
    else:
        config = _registry_config(tmp_path, "SHA256:someoneelse")
    edit = acts.attribute_synced_edit(
        payload, config=config, store=open_test_store(tmp_path), **kwargs
    )
    assert edit.quarantined and edit.actor is None
    assert not acts.edit_permitted(
        "ingest-answers", edit, config=config, store=open_test_store(tmp_path)
    )


def test_a_quarantined_edit_is_never_ingested(kb: Path, store: Any) -> None:
    from athenaeum.pending_merges import ingest_resolved_merges

    path = _checked_merge_sidecar(kb)
    quarantined = acts.SyncedEdit(True, "unsigned")
    before = path.read_text()
    assert ingest_resolved_merges(path, store=store, config=_policy(), edit=quarantined) == 0
    assert path.read_text() == before


def test_a_quarantined_edit_is_refused_on_a_single_user_install_too(
    tmp_path: Path, open_test_store: Any
) -> None:
    # A synced edit only exists in a separately held store: quarantine holds on every install.
    quarantined = acts.SyncedEdit(True, "unsigned")
    assert not acts.edit_permitted(
        "ingest-answers", quarantined, config=SINGLE_USER, store=open_test_store(tmp_path)
    )
    assert acts.edit_permitted(
        "ingest-answers", None, config=SINGLE_USER, store=open_test_store(tmp_path)
    )


# -- the approval policy value ---------------------------------------------------------------


def test_local_channels_is_the_only_accepted_approval_mode() -> None:
    base = _policy()["access"]
    assert compile_policy({**base, "approval": {"mode": "local-channels"}}).approval_mode == (
        "local-channels"
    )
    for bad in ("proven-human", "http", "", None, ["local-channels"]):
        with pytest.raises(PolicyError):
            compile_policy({**base, "approval": {"mode": bad}})
    with pytest.raises(PolicyError):
        compile_policy({**base, "approval": {"mode": "local-channels", "extra": 1}})


# -- a malformed attribution is refused, never upgraded ---------------------------------

GOOD = {"id": "person:ada", "kind": "person", "proof": "local-account", "channel": "cli"}


@pytest.mark.parametrize(
    "bad",
    [
        {**GOOD, "channel": "carrier-pigeon"},
        {**GOOD, "channel": ""},
        {k: v for k, v in GOOD.items() if k != "channel"},
        {**GOOD, "proof": "trust-me"},
        {k: v for k, v in GOOD.items() if k != "proof"},
        {**GOOD, "id": "unattributed"},
        {**GOOD, "id": ""},
        {**GOOD, "id": "   "},
        {k: v for k, v in GOOD.items() if k != "id"},
        {**GOOD, "kind": "librarian"},
        {**GOOD, "kind": "wizard"},
        {k: v for k, v in GOOD.items() if k != "kind"},
    ],
)
def test_a_malformed_recorded_actor_is_refused(
    tmp_path: Path, bad: dict[str, str], open_test_store: Any
) -> None:
    config = _policy()
    assert acts.authorize_recorded(
        "ingest-answers", GOOD, config=config, store=open_test_store(tmp_path)
    ).allowed, "the well-formed block is accepted"
    v = acts.authorize_recorded(
        "ingest-answers", bad, config=config, store=open_test_store(tmp_path)
    )
    assert not v.allowed


def test_only_an_absent_block_is_the_operators_hand_edit(
    tmp_path: Path, open_test_store: Any
) -> None:
    config = _policy()
    for absent in (None, {}):
        v = acts.authorize_recorded(
            "ingest-answers", absent, config=config, store=open_test_store(tmp_path)
        )
        assert v.allowed and v.actor == "person:ada" and v.proof == "local-account"


def test_a_malformed_answer_file_attribution_is_not_applied(kb: Path) -> None:
    _queue(kb)
    qid = _first_question_id(kb)
    _write_answer(
        kb,
        qid,
        {"id": "unattributed", "kind": "person", "proof": "local-account", "channel": "cli"},
    )
    report = apply_decision_answers(_store_of(kb), config=_policy())
    assert [o.error_code for o in report.outcomes] == ["act_not_permitted"]


# -- ingestion reads the config itself and fails closed -------------------------------------


def _write_config(root: Path, text: str) -> None:
    (root / "athenaeum.yaml").write_text(text)


def test_ingest_resolved_merges_loads_the_config_when_none_is_given(kb: Path, store: Any) -> None:
    from athenaeum.pending_merges import ingest_resolved_merges

    path = _checked_merge_sidecar(kb)
    _write_config(
        kb,
        "access:\n  version: 2\n  operator: person:ada\n  stores:\n    main:\n"
        f"      location: {MAIN}\n  grants:\n    - {{to: owner, rights: [read], 'on': main}}\n",
    )
    before = path.read_text()
    assert ingest_resolved_merges(path, store=store) == 0
    assert path.read_text() == before


def test_a_config_that_fails_to_load_applies_nothing(kb: Path, store: Any) -> None:
    from athenaeum.answer_ingest import ingest_answers
    from athenaeum.pending_merges import ingest_resolved_merges

    merges = _checked_merge_sidecar(kb)
    pending = kb / "wiki" / "_pending_questions.md"
    _queue(kb)
    pending.write_text(pending.read_text().replace("- [ ]", "- [x]", 1) + "\n**Answer**: yes\n")
    _write_config(kb, "access: [this is: not valid yaml\n")
    before = (merges.read_text(), pending.read_text())
    assert ingest_resolved_merges(merges, store=store) == 0
    assert ingest_answers(pending, _store_of(kb)) == 0
    assert (merges.read_text(), pending.read_text()) == before


def test_a_single_user_ingest_with_no_config_is_unchanged(kb: Path, store: Any) -> None:
    from athenaeum.pending_merges import ingest_resolved_merges

    path = _checked_merge_sidecar(kb)
    assert ingest_resolved_merges(path, store=store) == 1


# -- the commands: a corrupt athenaeum.yaml on an install that had an `access:` block ------

ACCESS_YAML = (
    "access:\n  version: 2\n  operator: person:ada\n  stores:\n    main:\n"
    f"      location: {MAIN}\n  grants:\n    - {{to: owner, rights: [read, approve], 'on': main}}\n"
)


def _cli(argv: list[str]) -> tuple[int, str]:
    import io
    from contextlib import redirect_stderr, redirect_stdout

    from athenaeum.cli import main as cli_main

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue() + err.getvalue()


#: What the working install's athenaeum.yaml is replaced with, once its queues are filled:
#: a store with a broken one takes no write.
CORRUPT = "access: [this is: not valid yaml\n"


@pytest.fixture
def working_install(kb: Path) -> Path:
    """An install whose `access:` block grants approve; a test then corrupts the file."""
    _write_config(kb, ACCESS_YAML)
    return kb


def test_the_working_install_is_not_refused_by_these_commands(kb: Path) -> None:
    """Control: the same commands do apply when the config is intact."""
    _write_config(kb, ACCESS_YAML)
    _checked_merge_sidecar(kb)
    rc, out = _cli(["ingest-merges", "--path", str(kb)])
    assert rc == 0 and "Archived 1 resolved merge" in out, out


def test_ingest_merges_command_applies_nothing_on_a_corrupt_config(working_install: Path) -> None:
    kb = working_install
    path = _checked_merge_sidecar(kb)
    _write_config(kb, CORRUPT)
    before = path.read_text()
    rc, out = _cli(["ingest-merges", "--path", str(kb)])
    assert rc == 1 and "athenaeum.yaml cannot be used" in out, out
    assert path.read_text() == before


def test_ingest_answers_command_applies_nothing_on_a_corrupt_config(working_install: Path) -> None:
    kb = working_install
    _queue(kb)
    qid = _first_question_id(kb)
    _write_answer(kb, qid, None)  # a recorded answer, as `decisions answer` would leave it
    pending = kb / "wiki" / "_pending_questions.md"
    before = pending.read_text()
    _write_config(kb, CORRUPT)
    rc, out = _cli(["ingest-answers", "--path", str(kb)])
    assert pending.read_text() == before, out
    assert "- [x]" not in pending.read_text()


def test_decisions_answer_command_writes_nothing_on_a_corrupt_config(working_install: Path) -> None:
    kb = working_install
    _queue(kb)
    qid = _first_question_id(kb)
    _write_config(kb, CORRUPT)
    rc, out = _cli(
        [
            "decisions",
            "answer",
            "--path",
            str(kb),
            "--id",
            qid,
            "--type",
            "question",
            "--answer",
            json.dumps({"verdict": "yes"}),
            "--json",
        ]
    )
    assert rc != 0, out
    assert json.loads(out)["error_code"] == "forbidden"
    assert not list((kb / "raw" / "answers").glob("*.md"))


def test_apply_decision_answers_refuses_on_a_corrupt_config(working_install: Path) -> None:
    kb = working_install
    _queue(kb)
    qid = _first_question_id(kb)
    _write_answer(kb, qid, None)
    _write_config(kb, CORRUPT)
    # the caller holds a (stale) single-user config; the file on disk is what is not trusted
    report = apply_decision_answers(_store_of(kb), config=SINGLE_USER)
    assert [o.error_code for o in report.outcomes] == ["act_not_permitted"]


def test_the_stdio_tools_refuse_on_a_corrupt_config(working_install: Path) -> None:
    kb = working_install
    _queue(kb)
    qid = _first_question_id(kb)
    server = _server(kb, config=SINGLE_USER)
    _write_config(kb, CORRUPT)

    async def _run() -> Any:
        return (await server.get_tool("resolve_question")).fn(
            id=qid, answer="yes", apply="deferred"
        )

    out = asyncio.run(_run())
    assert out["ok"] is False and out["error_code"] == "forbidden"


# -- answering a proposed policy edit is the manage-policy act --------------------------------
#
# A capture rule proposed over HTTP (``set_capture_rule`` files a ``relevance-policy-edit``
# queue item) is applied by answering that item. Applying a rule is ``manage-policy``, so
# answering the item needs ``manage-policy`` too, at the CLI and at ingestion; ``approve``
# alone, which answers every other queue item, is not enough.

_TAGS = "| Tag | U |\n|---|---|\n| personal | x |\n"
_TYPES = "| Type | D |\n|---|---|\n| person | x |\n"
_APPROVE_ONLY = [{"to": "owner", "rights": ["read", "approve"], "on": "main"}]
_POLICY_ONLY = [{"to": "owner", "rights": ["read", "manage-policy"], "on": "main"}]


def test_the_right_an_answer_needs_follows_its_decision_type() -> None:
    for name in ("decisions answer", "ingest-answers"):
        assert acts.required_right(name, "relevance-policy-edit") is Right.MANAGE_POLICY
        assert acts.required_right(name, "question") is Right.APPROVE
        assert acts.required_right(name, "merge") is Right.APPROVE
        assert acts.required_right(name) is Right.APPROVE
    # Only the queue-answering acts follow the item; a tool act keeps its own right.
    assert acts.required_right("resolve_question", "relevance-policy-edit") is Right.APPROVE
    assert acts.required_right("ingest-merges", "relevance-policy-edit") is Right.APPROVE
    assert acts.required_right("erase-everything", "relevance-policy-edit") is None
    assert set(acts.DECISION_TYPE_RIGHTS.values()) <= set(Right.ACTS)


@pytest.fixture
def policy_kb(tmp_path: Path, store: Any) -> Path:
    schema = tmp_path / "wiki" / "_schema"
    schema.mkdir(parents=True, exist_ok=True)
    (schema / "tags.md").write_text(_TAGS)
    (schema / "types.md").write_text(_TYPES)
    (tmp_path / "raw").mkdir(exist_ok=True)
    return tmp_path


def _proposed_rule(kb: Path) -> str:
    from athenaeum.relevance_policy_edit import file_rule_edit_proposal

    record, created = file_rule_edit_proposal(_store_of(kb), "never", tag="personal")
    assert created
    return str(record["id"])


def _policy_file(kb: Path) -> Path:
    from athenaeum.relevance_policy import POLICY_FILENAME

    return kb / "wiki" / "_schema" / POLICY_FILENAME


def _answer_proposal(kb: Path, proposal_id: str, verdict: str = "approve") -> Path:
    return write_decision_answer(
        _store_of(kb),
        decision_id=proposal_id,
        decision_type="relevance-policy-edit",
        verdict=verdict,
        shown_fingerprint=min(
            current_fingerprints(_store_of(kb), "relevance-policy-edit", proposal_id), default=""
        ),
    )


@pytest.mark.parametrize("verdict", ["approve", "reject"])
def test_ingestion_refuses_a_policy_edit_answer_from_an_actor_with_approve_only(
    policy_kb: Path, verdict: str
) -> None:
    from athenaeum.relevance_policy_edit import list_pending_proposals

    proposal_id = _proposed_rule(policy_kb)
    _answer_proposal(policy_kb, proposal_id, verdict)
    report = apply_decision_answers(_store_of(policy_kb), config=_policy(_APPROVE_ONLY))
    (outcome,) = report.outcomes
    assert not outcome.applied and outcome.error_code == "act_not_permitted"
    assert not _policy_file(policy_kb).exists()
    assert [r["id"] for r in list_pending_proposals(_store_of(policy_kb))] == [proposal_id]


def test_ingestion_applies_a_policy_edit_answer_from_an_actor_with_manage_policy(
    policy_kb: Path,
) -> None:
    from athenaeum.relevance_policy_file import load_relevance_policy

    proposal_id = _proposed_rule(policy_kb)
    _answer_proposal(policy_kb, proposal_id)
    report = apply_decision_answers(_store_of(policy_kb), config=_policy(_POLICY_ONLY))
    assert [o.applied for o in report.outcomes] == [True], report.outcomes
    assert load_relevance_policy(_store_of(policy_kb)).resolve(tags=["personal"]) == "never"


def test_a_single_user_policy_edit_answer_is_applied_as_before(policy_kb: Path) -> None:
    proposal_id = _proposed_rule(policy_kb)
    _answer_proposal(policy_kb, proposal_id)
    report = apply_decision_answers(_store_of(policy_kb), config=SINGLE_USER)
    assert [o.applied for o in report.outcomes] == [True], report.outcomes
    assert _policy_file(policy_kb).exists()


def _cli_policy_answer(
    kb: Path, config: dict[str, Any], proposal_id: str, monkeypatch: Any
) -> int:
    import argparse

    from athenaeum import _cmd_decisions

    monkeypatch.setattr(_cmd_decisions, "load_config", lambda _root: config)
    monkeypatch.setattr(_cmd_decisions, "_resolve_knowledge_root", lambda _args: kb)
    args = argparse.Namespace(
        id=proposal_id,
        type="relevance-policy-edit",
        answer=json.dumps({"verdict": "approve"}),
        json=True,
        apply="deferred",
        path=str(kb),
    )
    return _cmd_decisions._cmd_answer(args)


def test_the_cli_refuses_a_policy_edit_answer_without_manage_policy(
    policy_kb: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposal_id = _proposed_rule(policy_kb)
    assert _cli_policy_answer(policy_kb, _policy(_APPROVE_ONLY), proposal_id, monkeypatch) != 0
    assert not list((policy_kb / "raw" / "answers").glob("*.md"))


def test_the_cli_records_a_policy_edit_answer_with_manage_policy(
    policy_kb: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposal_id = _proposed_rule(policy_kb)
    assert _cli_policy_answer(policy_kb, _policy(_POLICY_ONLY), proposal_id, monkeypatch) == 0
    assert len(list((policy_kb / "raw" / "answers").glob("*.md"))) == 1


def test_the_decision_log_records_manage_policy_for_a_policy_edit_answer(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, open_test_store: Any
) -> None:
    cache = tmp_path_factory.mktemp("cache")  # outside the store root
    verdict = acts.authorize_recorded(
        "ingest-answers",
        None,
        config=_policy(_APPROVE_ONLY),
        store=open_test_store(tmp_path),
        cache_dir=cache,
        decision_type="relevance-policy-edit",
    )
    assert not verdict.allowed
    led = local.ledger("access_decision_log", cache_dir=cache, key="main")
    rows = list(led.iter_reversed())
    assert rows and rows[0]["right"] == "manage-policy" and rows[0]["outcome"] == "denied"


# -- who a recorded person id resolves to -------------------------------------------------------


def _registry_people(tmp_path: Path) -> dict[str, Any]:
    (tmp_path / "principals.yaml").write_text(
        "version: 2\n"
        "people:\n  - id: ada\n    label: Ada\n  - id: bea\n    label: Bea\n"
        "services:\n  - id: robot\n    label: Robot\n    owner: ada\n"
    )
    return _policy(
        [{"to": "everyone", "rights": ["read", "approve"], "on": "main"}],
        operator="person:root",
    )


@pytest.mark.parametrize(
    ("ident", "allowed"),
    [
        ("person:bea", True),  # a registry person, spelled as grants spell it
        ("bea", True),  # the bare registry id
        ("wizard:bea", False),  # any other prefix is not a person spelling
        ("service:bea", False),
        ("robot", False),  # a service is never a recorded person
        ("person:robot", False),
        ("person:nobody", False),
    ],
)
def test_a_recorded_person_resolves_only_through_the_person_prefix(
    tmp_path: Path, ident: str, allowed: bool, open_test_store: Any
) -> None:
    verdict = acts.authorize_recorded(
        "ingest-answers",
        {"id": ident, "kind": "person", "proof": "local-account", "channel": "cli"},
        config=_registry_people(tmp_path),
        store=open_test_store(tmp_path),
    )
    assert verdict.allowed is allowed, verdict


@pytest.mark.parametrize(
    "command",
    [
        ["ingest-merges"],
        ["ingest-answers"],
        ["reresolve-questions"],
        ["access", "migrate", "--apply"],
        ["dedupe", "persons", "--apply"],
        ["decay-sweep", "--apply"],
    ],
    ids=" ".join,
)
def test_a_command_that_would_do_nothing_on_a_corrupt_config_fails(
    working_install: Path, command: list[str]
) -> None:
    kb = working_install
    _write_config(kb, CORRUPT)
    root = ["--knowledge-root"] if command[0] == "dedupe" else ["--path"]
    before = {p: p.read_bytes() for p in (kb / "wiki").rglob("*") if p.is_file()}

    rc, out = _cli([*command, *root, str(kb)])

    assert rc == 1, out
    assert f"{kb.resolve() / 'athenaeum.yaml'} cannot be used" in out
    assert {p: p.read_bytes() for p in (kb / "wiki").rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    "command",
    [
        ["repair", "--bounce-fold", "--apply"],
        ["repair", "--contact-records"],
        ["repair", "--value-quoting"],
        ["repair", "--all", "--apply"],
        ["repair", "--fold-targets", "--apply"],
        ["repair", "--tombstone-status"],
        ["repair", "--backfill-sources", "--apply"],
        ["storage", "move-private", "--apply"],
        ["pii-restore", "--apply"],
        ["decisions", "scan-retractions"],
        ["decisions", "revalidate", "--apply"],
        ["decisions", "recompare", "--apply"],
        ["decisions", "scrub-pii", "--apply"],
        ["dedupe", "wiki-pages"],
        ["fold-migrate", "--apply"],
        ["access", "log", "archive", "--apply"],
        ["calibration", "close-not-applicable", "--apply"],
        ["calibration", "review", "--id", "a", "--verdict", "approve"],
    ],
    ids=" ".join,
)
def test_a_command_that_writes_stops_on_a_corrupt_config(
    working_install: Path, command: list[str]
) -> None:
    kb = working_install
    _write_config(kb, CORRUPT)
    named = command[0] in ("repair", "pii-restore")
    root = ["--knowledge-root"] if named else ["--path"]
    before = {p: p.read_bytes() for p in (kb / "wiki").rglob("*") if p.is_file()}

    rc, out = _cli([*command, *root, str(kb)])

    assert rc == 1, out
    assert f"{kb.resolve() / 'athenaeum.yaml'} cannot be used" in out, out
    assert {p: p.read_bytes() for p in (kb / "wiki").rglob("*") if p.is_file()} == before
