"""What a served caller learns about a page a privacy rule keeps private (athenaeum#4486).

A caller who may not read the private store gets, from every tool, the same reply for the
uid, name and address of a page that is there and for ones that no page has.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import storage
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from tests.test_access_serve_policy import PRINCIPALS
from tests.test_mcp_oauth_resource_server import ISSUER
from tests.test_page_rules import (
    COMPANY_PAGE,
    LABEL_RULE,
    MARKER,
    MOVED,
    PERSON_PAGE,
    PERSON_UID,
    config,
    holding,
    labelled,
    opened,
)
from tests.test_page_rules import cache as cache
from tests.test_page_rules import root as root
from tests.test_serve_vault_read_4276 import (
    ALLOWED_SUBJECT,
    OTHER_SUBJECT,
    SERVICE_SUBJECT,
    _config,
    _mcp_client,
    _serve_and_call,
    _text,
)
from tests.test_serve_vault_read_4276 import _fresh_rights as _fresh_rights
from tests.test_serve_vault_read_4276 import (
    _no_ambient_serve_auth_env as _no_ambient_serve_auth_env,
)
from tests.test_serve_vault_read_4276 import issuer as issuer
from tests.test_vault_read_grant import seed_two_vaults

#: uid, name, alias, address, profile: of the page that is there, and of one that is not.
THERE = ("priv0001", "Zelda Moor", "Zeemo", "zelda.m@home.example.com", "zelda-moor")
NONE = ("priv0002", "Zerda Maar", "Zaamo", "zerda.m@home.example.com", "zerda-maar")
SECRET = "sable harbour"


def _page(of: tuple[str, ...]) -> str:
    uid, name, alias, mail, profile = of
    return (
        f"---\nuid: {uid}\ntype: person\nname: {name}\naliases: [{alias}]\nemails: [{mail}]\n"
        f"linkedin_url: https://linkedin.example/in/{profile}\naccess: personal\n"
        f"do_not_email: true\n---\n\n# {name}\n\nWrite to {mail} about the {SECRET}.\n"
    )


def _asked(of: tuple[str, ...]) -> Iterator[tuple[str, dict[str, Any]]]:
    uid, name, alias, mail, profile = of
    for kind in ("person", "concept"):
        for extra in ({}, {"include_sensitive": True}):
            yield "read_entity", {"uid": uid, "entity_class": kind, **extra}
    for given in (name, uid.upper(), f"whole-pages/{uid}"):
        yield "read_entity", {"uid": given, "entity_class": "person"}
    for query in (uid, name, alias, mail, f"https://linkedin.example/in/{profile}"):
        for sensitive in (False, True):
            yield "recall", {"query": query, "include_sensitive": sensitive}
    yield "enumerate_entities", {"entity_type": "person", "include_sensitive": True}
    for field, value in (("name", name), ("uid", uid)):
        yield (
            "enumerate_entities",
            {
                "entity_type": "person",
                "predicates": [{"fields": field, "kind": "eq", "value": value}],
            },
        )
    question = f"Is [[{uid}]] {name} {mail} right?"
    yield "raise_decision", {"question": question, "context": f"uid {uid}", "entity": name}
    yield "remember", {"content": f"---\nuid: {uid}\ntype: person\nname: {name}\n---\n\nNew.\n"}
    yield "resolve_question", {"id": uid, "answer": name}
    yield "resolve_merge", {"id": uid, "decision": "reject"}
    yield "list_pending_questions", {}
    yield "list_pending_decisions", {"include_sensitive": True}
    yield "queue_digest", {}


def _same(reply: str, of: tuple[str, ...]) -> str:
    """*reply* with what was asked for, times and random names left out."""
    for value, sign in zip(of, ("UID", "NAME", "ALIAS", "MAIL", "PROFILE"), strict=True):
        for form in (str, str.lower, str.upper):
            reply = reply.replace(form(value), sign)
    reply = re.sub(r"\d{4}-\d\d-\d\d[T ][\d:.]+(Z|\+00:00)?|\d{8}T\d{6}Z", "TIME", reply)
    return re.sub(r"\b[0-9a-f]{8,64}\b", "HEX", reply)


def _served(tmp_path: Path, stores: str) -> Path:
    """A store with one page a rule keeps in ``private``, and an ``access:`` policy that does
    or does not name that location, beside other vaults or alone."""
    root = seed_two_vaults(tmp_path / "knowledge")
    cfg = _config()
    private = {**cfg["storage"]["adapters"]["vault_b"], "surface_root": "private"}
    if stores.startswith("alone"):
        cfg["storage"] = {"adapters": {}, "history": "none"}
        cfg["access"]["stores"].pop("va")
        cfg["access"]["grants"] = [g for g in cfg["access"]["grants"] if g["on"] != "va"]
    cfg["storage"]["adapters"]["private"] = private
    if stores.endswith("named"):
        cfg["access"]["stores"]["own"] = {"location": "private"}
        cfg["access"]["grants"].append({"to": "owner", "rights": ["read"], "on": "own"})
    cfg["access"]["grants"] += [
        {"to": who, "rights": ["propose"], "on": "main"} for who in ("service:bot", "person:other")
    ]
    cfg["privacy"] = {"rules": [{**LABEL_RULE, "to": {"store": "private"}}]}
    known = json.loads(json.dumps(PRINCIPALS))
    known["people"].append(
        {"id": "other", "label": "Other", "identities": [{"iss": ISSUER, "sub": OTHER_SUBJECT}]}
    )
    (root / "principals.yaml").write_text(yaml.safe_dump(known), encoding="utf-8")
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    folder = root / "private" / storage.WHOLE_PAGES_DIR
    folder.mkdir(parents=True)
    (folder / f"{THERE[0]}-zelda-moor.md").write_text(_page(THERE), encoding="utf-8")
    return root


@pytest.mark.parametrize("subject", [ALLOWED_SUBJECT, OTHER_SUBJECT, SERVICE_SUBJECT])
@pytest.mark.parametrize("stores", ["others-named", "others", "alone-named", "alone"])
def test_every_tool_answers_as_if_the_page_were_not_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, issuer: Any, stores: str, subject: str
) -> None:
    root = _served(tmp_path, stores)
    replies: list[tuple[str, dict[str, Any], str, str]] = []

    def calls(server: Any) -> str:
        app = server.http_app(path="/mcp")

        async def go() -> None:
            async with app.router.lifespan_context(app):
                async with _mcp_client(app, issuer.mint(sub=subject)) as client:

                    async def ask(tool: str, given: dict[str, Any], of: tuple[str, ...]) -> str:
                        got = await client.call_tool(tool, given, raise_on_error=False)
                        return _same(f"{got.is_error} {_text(got)}", of)

                    for (tool, one), (_tool, other) in zip(
                        _asked(THERE), _asked(NONE), strict=True
                    ):
                        there = await ask(tool, one, THERE)
                        replies.append((tool, one, there, await ask(tool, other, NONE)))

        asyncio.run(go())
        return ""

    _serve_and_call(
        monkeypatch, root, calls, "--transport", "http", jwks_http_client=issuer.http_client()
    )
    told = [(tool, given, one, other) for tool, given, one, other in replies if one != other]
    assert told == []
    said = " ".join(one for _tool, _given, one, _other in replies)
    assert SECRET not in said and "whole-pages/priv" not in said and '"withheld": true' not in said
    # The calls did reach the tools.
    assert sum(one.startswith("False") for _t, _g, one, _o in replies) > len(replies) // 2


@pytest.mark.parametrize("policy", ["none", "main", "main-and-vault"])
@pytest.mark.parametrize("rule", [False, True], ids=["no-rule", "rule"])
def test_the_owner_on_this_machine_goes_by_the_policy_too(
    root: Path,
    cache: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    rule: bool,
) -> None:
    """Without an ``access:`` policy nothing changes for the owner. With one that gives him no
    right to the private store, a merge that makes a new page is refused under a page rule."""
    cfg = config(*([LABEL_RULE] if rule else []))
    if policy != "none":
        every = ["read", "propose", "write", "compile", "approve"]
        grants = [{"to": "owner", "rights": every, "on": "main"}]
        if policy == "main-and-vault":
            grants.append({"to": "owner", "rights": ["read"], "on": "own"})
        cfg["access"] = {
            "version": 2,
            "contact_details": "readable",
            "stores": {
                "main": {"location": "wiki-markdown-embedded"},
                "own": {"location": "vault"},
            },
            "grants": grants,
        }
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    if rule:
        (root / MOVED).mkdir(parents=True)
        (root / "wiki" / PERSON_PAGE).rename(root / MOVED / PERSON_PAGE)
    draft = labelled("internal", body="zzmerged").replace(PERSON_UID, "cccc0010")
    with opened(root) as store:
        write_pending_merge(
            root / "wiki" / "_pending_merges.md", merge_target_name="Merged Page",
            sources=[COMPANY_PAGE], rationale="same", confidence=0.9, store=store,
            write_kind="create-merged", draft_merged_body=draft,
        )  # fmt: skip
    # A folder no store of this process has opened, as for a server that starts.
    served = tmp_path / "served"
    shutil.copytree(root, served)
    (merge,) = parse_pending_merges(served / "wiki" / "_pending_merges.md")

    def calls(server: Any) -> str:
        from fastmcp import Client

        async def go() -> list[str]:
            async with Client(server) as client:
                read = {"entity_class": "person", "include_sensitive": True}
                asked = (
                    ("resolve_merge", {"id": merge.id, "decision": "approve"}),
                    ("read_entity", {"uid": PERSON_UID, **read}),
                    ("read_entity", {"uid": "cccc0011", **read}),
                )
                got = [await client.call_tool(*each, raise_on_error=False) for each in asked]
                return [_text(each) for each in got]

        return json.dumps(asyncio.run(go()))

    approved, read, unknown = json.loads(_serve_and_call(monkeypatch, served, calls))
    if rule and policy == "main":
        assert "private_store_not_readable" in approved and holding(served, "zzmerged") <= {
            "wiki/_pending_merges.md"
        }
        assert MARKER not in read and read.replace(PERSON_UID, "cccc0011") == unknown
    else:
        assert json.loads(approved)["ok"] is True
        assert MARKER in read
