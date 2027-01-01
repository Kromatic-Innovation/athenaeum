"""What a served caller learns about a page a privacy rule keeps private (athenaeum#4486).

A caller who may not read the private store gets, from every tool, the same reply for the
uid, name and address of a page that is there and for ones that no page has.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from athenaeum import pii, storage
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.storage import load_config
from athenaeum.stuck_ledger import start_private_list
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


#: Raw files a rule for the label ``personal`` picks, by name below ``raw/``.
PICKED = {
    "auto-memory/scope/feedback_picked.md": "name: Kettle one\ntype: feedback\naccess: personal",
    # YAML cannot read the second line; the label is there all the same.
    "auto-memory/scope/feedback_broken.md": "name: Kettle two\nnote: a: b\naccess: personal",
    "auto-memory/scope/feedback_list.md": "type: feedback\nnote: a: b\naccess:\n  - personal",
    # The label comes after more text than is read at first.
    "auto-memory/scope/feedback_long.md": f"type: feedback\nnote: {'x ' * 40000}\naccess: personal",
    "claude-session/20260101T000000Z-aaaaaaaa.md": "access: personal",
    "claude-session/20260101T000001Z-bbbbbbbb.md": (
        "uid: wait0001\ntype: person\nname: Wanda Waiting\naccess: personal"
    ),
}
OPEN = {
    "auto-memory/scope/feedback_open.md": "name: Kettle three\ntype: feedback",
    "auto-memory/scope/feedback_label.md": "name: Kettle four\ntype: feedback\naccess: internal",
    "claude-session/20260101T000002Z-cccccccc.md": "source: x",
    "claude-session/20260101T000003Z-dddddddd.md": (
        "uid: open0001\ntype: person\nname: Olga Open\naccess: internal"
    ),
}


def _mark(name: str) -> str:
    """The word that only the raw file *name* says."""
    return "zz" + "".join(c for c in Path(name).stem if c.isalpha()).lower()


def _pointer(name: str) -> str:
    """The pointer to a withheld value in the raw file *name*: each file has another value."""
    record = hashlib.sha256(name.encode()).hexdigest()[:32]
    return f"[sensitive:contact-details:{record} — value withheld]"


def _raw(root: Path, files: dict[str, str]) -> None:
    for name, meta in files.items():
        path = root / "raw" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        body = f"zzkettle {_mark(name)}. {_pointer(name)}"
        text = f"---\n{meta}\ndescription: about the kettle\n---\n\n{body}\n"
        path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("backend", ["keyword", "fts5"])
@pytest.mark.parametrize("by", ["rule", "route"])
def test_a_picked_raw_file_is_shown_only_to_those_who_may_read_its_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, issuer: Any, backend: str, by: str
) -> None:
    """To anybody else every reply is the one of a store without the file."""
    replies: dict[str, dict[str, list[str]]] = {}
    for name, files in (("with", {**OPEN, **PICKED}), ("without", OPEN)):
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / name / "cache"))
        root = _served(tmp_path / name, "others-named")
        cfg = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
        cfg["search_backend"] = backend
        if by == "route":  # the type alone keeps them in the private location (athenaeum#3174)
            del cfg["privacy"]
            cfg["storage"]["routes"] = [{"page_type": "secretkind", "to": ["private"]}]
            own = re.compile(r"access:\s+(- )?personal")
            files = {n: own.sub("type: secretkind", m) for n, m in files.items()}
        cfg["access"]["grants"].append({"to": "person:other", "rights": ["read"], "on": "own"})
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
        reader = {"rights": ["read"], "members": [{"iss": ISSUER, "sub": OTHER_SUBJECT}]}
        declared = {"version": 1, "store_id": "st_q7m2xk4vwz5e", "roles": {"reader": reader}}
        (root / "private" / "_store").mkdir()
        (root / "private" / "_store" / "access.yaml").write_text(yaml.safe_dump(declared), "utf-8")
        _raw(root, files)
        # As after a run: the machine has its list of notes about private pages.
        start_private_list(SimpleNamespace(directory=lambda *_a, root=root, **_k: root / "wiki"))
        if backend != "keyword":
            # In a process of its own: a store opened here would be asked for its rights too.
            command = [sys.executable, "-m", "athenaeum.cli", "reindex", "--path", str(root)]
            subprocess.run([*command, "--cache-dir", str(root.parent / "cache")], check=True)
        got: dict[str, list[str]] = {}

        def calls(server: Any, got: dict[str, list[str]] = got) -> str:
            app = server.http_app(path="/mcp")

            async def go() -> None:
                async with app.router.lifespan_context(app):
                    for subject in (ALLOWED_SUBJECT, SERVICE_SUBJECT, OTHER_SUBJECT):
                        async with _mcp_client(app, issuer.mint(sub=subject)) as client:
                            for tool, given in _raw_questions():
                                reply = await client.call_tool(tool, given, raise_on_error=False)
                                assert "sensitive:contact-details:" not in _text(reply)
                                got.setdefault(subject, []).append(_same(_text(reply), THERE))
                                more = "limit" in given and json.loads(_text(reply))["next_cursor"]
                                if more:
                                    given = {**given, "cursor": more}
                                    reply = await client.call_tool(tool, given)
                                    got[subject].append(_same(_text(reply), THERE))

            asyncio.run(go())
            return ""

        key = {"jwks_http_client": issuer.http_client()}
        with monkeypatch.context() as patched:
            _serve_and_call(patched, root, calls, "--transport", "http", **key)
        replies[name] = got
    for subject in (ALLOWED_SUBJECT, SERVICE_SUBJECT):
        assert replies["with"][subject] == replies["without"][subject]
    shut, open_ = ("".join(replies["with"][who]) for who in (ALLOWED_SUBJECT, OTHER_SUBJECT))
    assert not [name for name in PICKED if _mark(name) in shut or Path(name).stem in shut]
    assert '"Wanda Waiting"' not in shut
    if backend == "fts5":  # the other engine searches the wiki, and here finds names only
        assert not [name for name in OPEN if _mark(name) not in shut]
        # Of a value nobody here may read, a file that is shown has the fixed marker only
        # (athenaeum#4510).
        assert "[sensitive:contact-details — value withheld]" in shut
        if by == "rule":  # recall shows nobody a file that says it is of a routed type
            assert not [name for name in PICKED if _mark(name) not in open_]
            assert '"Wanda Waiting"' in open_


def _raw_questions() -> Iterator[tuple[str, dict[str, Any]]]:
    for query in ("zzkettle", "about the kettle", "Kettle one", "Wanda Waiting", "wait0001"):
        for limit in (1, 10):
            yield "recall", {"query": query, "top_k": limit}
    yield "recall", {"query": "zzkettle", "type": "person", "top_k": 10}
    yield "enumerate_entities", {"entity_type": "person"}
    yield "enumerate_entities", {"entity_type": "person", "limit": 1}
    yield "enumerate_entities", {"entity_type": "feedback"}
    yield "entity_schema", {}
    yield "read_entity", {"uid": "wait0001", "entity_class": "person"}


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


def test_a_file_in_place_of_the_folder_of_whole_pages_is_no_page(root: Path, cache: Path) -> None:
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(LABEL_RULE)), encoding="utf-8")
    (root / MOVED).parent.mkdir(parents=True, exist_ok=True)
    (root / MOVED).write_text("no folder\n", encoding="utf-8")
    with opened(root) as store:
        assert pii.vault_page_path(store, load_config(root), "cccc0012") is None


def _plain_server(root: Path, *, over_http: bool, sensitive_reads: bool) -> Any:
    from athenaeum import access
    from athenaeum.mcp_server import create_server
    from athenaeum.remote_policy import build_remote_policy

    settings, cache = load_config(root), root.parent / "cache"
    options: dict[str, Any] = {}
    if over_http:
        policy = build_remote_policy(profile="remote", sensitive_reads=sensitive_reads)
        options = {"transport": "http", "remote_policy": policy}
    with access.authorizing():
        store = storage.open_facade(  # as `athenaeum serve` opens it
            settings, root, cache_dir=cache, vault_read_allowed=lambda caller, vault: True
        )
        return create_server(store, cache_dir=cache, config=settings, **options)


def _said(server: Any, tool: str, **arguments: Any) -> str:
    try:
        reply = asyncio.run(server.call_tool(tool, arguments))
    except Exception as exc:  # noqa: BLE001 - the words of a refusal are a reply too
        return f"{type(exc).__name__}: {exc}"
    return json.dumps(reply.structured_content)


@pytest.mark.parametrize("route", ["rule", "page-type"])
def test_a_store_without_a_policy_gives_a_remote_caller_one_answer(
    root: Path, cache: Path, route: str
) -> None:
    kind = "person"
    if route == "rule":
        (root / MOVED).mkdir(parents=True)
        (root / "wiki" / PERSON_PAGE).rename(root / MOVED / PERSON_PAGE)
    else:
        kind = "reference"
        (root / "wiki" / PERSON_PAGE).unlink()
        cfg = config(routes=[{"page_type": kind, "to": ["vault"]}])
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
        (root / "vault").mkdir()
        text = f"---\nuid: {PERSON_UID}\ntype: {kind}\nname: Ada\n---\n\n{MARKER}\n"
        (root / "vault" / PERSON_PAGE).write_text(text, encoding="utf-8")
    other = "eeee0009"
    for sensitive_reads in (False, True):
        remote = _plain_server(root, over_http=True, sensitive_reads=sensitive_reads)
        for flag in (False, True):
            asked = {"entity_class": kind, "include_sensitive": flag}
            there = _said(remote, "read_entity", uid=PERSON_UID, **asked)
            none = _said(remote, "read_entity", uid=other, **asked)
            assert "not found" in none and str(root) not in there + none
            if sensitive_reads:  # this one may read it, and asks for it or not
                assert ("withheld" in there) is not flag and (MARKER in there) is flag
            else:
                assert there.replace(PERSON_UID, other) == none
    local = _plain_server(root, over_http=False, sensitive_reads=True)
    shut = _said(local, "read_entity", uid=PERSON_UID, entity_class=kind)
    assert "withheld" in shut and MARKER not in shut


def test_no_reply_to_a_remote_caller_names_a_folder_of_the_server(root: Path, cache: Path) -> None:
    from athenaeum.answers import raise_pending_question

    outside = root.parent / "elsewhere"
    queue = root / "wiki" / "_pending_questions.md"
    with opened(root) as store:
        write_pending_merge(
            root / "wiki" / "_pending_merges.md", store=store, merge_target_name="Ada",
            sources=[str(root / "wiki" / PERSON_PAGE), str(outside / "b.md")],
            rationale="alike", draft_merged_body="Ada", confidence=0.9,
        )  # fmt: skip
    raise_pending_question(queue, "Which?", "One or two.", source=str(outside / "a.md"))
    remote = _plain_server(root, over_http=True, sensitive_reads=True)
    tools = sorted(tool.name for tool in asyncio.run(remote.list_tools()))
    given: dict[str, list[dict[str, Any]]] = {
        "read_entity": [
            {"uid": uid, "entity_class": kind, "include_sensitive": flag}
            for uid in (PERSON_UID, "bbbb0002", "none")
            for kind in ("person", "company", "nothing")
            for flag in (False, True)
        ],
        "recall": [{"query": "Ada Quill", "include_sensitive": flag} for flag in (False, True)],
        "enumerate_entities": [{"entity_type": "person"}, {"entity_type": "nothing"}],
        "remember": [{"content": "Ada Quill likes marmalade."}, {"content": ""}],
        "raise_decision": [{"question": "Right?", "context": "Ada"}],
        "set_capture_rule": [{"verdict": "never", "type": "person"}, {"verdict": "x"}],
    }
    for tool in tools:
        for arguments in given.get(tool, [{}]):
            said = _said(remote, tool, **arguments)
            assert str(root.parent) not in said, (tool, arguments, said)


@pytest.mark.parametrize("subject", [ALLOWED_SUBJECT, OTHER_SUBJECT])
def test_who_may_read_contact_details_is_told_of_a_note_that_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, issuer: Any, subject: str
) -> None:
    """The question about an address nobody looked up, for a caller with a grant and without."""
    from athenaeum.tiers import address_question
    from tests.privacy_support import MAPPED, seed
    from tests.test_queue_privacy import _escalate

    root = seed_two_vaults(tmp_path / "knowledge")
    cfg = _config()
    # Contact details are in ``vault_a`` alone.
    cfg["storage"]["routes"] = [r for r in cfg["storage"]["routes"] if r["to"] == ["vault_a"]]
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    known = json.loads(json.dumps(PRINCIPALS))
    known["people"].append(
        {"id": "other", "label": "Other", "identities": [{"iss": ISSUER, "sub": OTHER_SUBJECT}]}
    )
    (root / "principals.yaml").write_text(yaml.safe_dump(known), encoding="utf-8")
    reader = {"rights": ["read"], "members": [{"iss": ISSUER, "sub": ALLOWED_SUBJECT}]}
    store = {"version": 1, "store_id": "st_q7m2xk4vwz5d", "roles": {"reader": reader}}
    declared = root / "vault_a" / "_store" / "access.yaml"
    declared.write_text(yaml.safe_dump(store), encoding="utf-8")
    mail = "zelda.m@home.example.com"
    asked = address_question(
        mail, "not-looked-up", "sessions/a.md", f"Do not email {mail}.", opt_out=True
    )
    compiled = seed(tmp_path / "compiled", MAPPED)
    _escalate(compiled, asked)
    shutil.copy(compiled / "wiki" / "_pending_questions.md", root / "wiki")

    def calls(server: Any) -> list[Any]:
        app = server.http_app(path="/mcp")

        async def go() -> list[Any]:
            async with app.router.lifespan_context(app):
                async with _mcp_client(app, issuer.mint(sub=subject)) as client:
                    tools = ("list_pending_questions", "list_pending_decisions", "queue_digest")
                    return [json.loads(_text(await client.call_tool(tool, {}))) for tool in tools]

        return asyncio.run(go())

    questions, decisions, digest = _serve_and_call(
        monkeypatch, root, calls, "--transport", "http", jwks_http_client=issuer.http_client()
    )
    told = 1 if subject == ALLOWED_SUBJECT else 0
    assert [questions["total"], decisions["total"], digest["pending_total"]] == [told] * 3
    assert mail not in json.dumps([questions, decisions, digest])
