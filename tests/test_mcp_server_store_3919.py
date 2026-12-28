# SPDX-License-Identifier: Apache-2.0
"""What the served tools and ``remember`` do with the store and the wiki (athenaeum#3919).

Which store each tool reads and writes through, the wiki guard and override audit of
``remember_write``, a surface wiki through ``athenaeum serve``, and what a remote
caller is shown of the server's paths.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.cli import main
from athenaeum.relevance_policy_edit import read_audit
from athenaeum.storage.facade import facade_for
from tests.store_support import root_store
from tests.test_access_serve_policy import (
    ALL_RIGHTS,
    GRANTS,
    SERVICE_SUBJECT,
    World,
)
from tests.test_mcp_oauth_resource_server import _no_ambient_serve_auth_env as _env_fixture
from tests.test_mcp_oauth_resource_server import issuer as _issuer_fixture

_no_ambient_serve_auth_env = _env_fixture
issuer = _issuer_fixture

POLICY = (
    "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
    "| never | | personal | |\n"
)
PERSONAL = "---\ntype: person\nname: Ada Example\ntags: [personal]\n---\nLikes oat milk.\n"
GUARD = "Error: writes to wiki/ are not allowed."

CORPUS = {"embedded": True, "recallable": True, "merge_eligible": False}
OFF = {"embedded": False, "recallable": False, "merge_eligible": False}


def _surface(root: str, policy: dict[str, bool] = CORPUS) -> dict[str, Any]:
    return {"backing_store": "markdown", "surface_root": root, "corpus_policy": policy}


def _surface_config(root: str = "shared", policy: dict[str, bool] = CORPUS) -> dict[str, Any]:
    return {
        "storage": {"history": "none", "adapters": {"shared": _surface(root, policy)}},
        "search_backend": "keyword",
    }


def _knowledge(tmp_path: Path, config: dict[str, Any], surface: str = "shared") -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    (root / surface).mkdir(parents=True, exist_ok=True)
    (root / surface / "gizmo.md").write_text(
        "---\nuid: gizmo\nname: Gizmo Page\ntype: note\n---\n\nThe gizmo record.\n",
        encoding="utf-8",
    )
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return root


def _policy(wiki: Path) -> None:
    schema = wiki / "_schema"
    schema.mkdir(parents=True, exist_ok=True)
    (schema / "types.md").write_text("| Type |\n|---|\n| person |\n", encoding="utf-8")
    (schema / "tags.md").write_text("| Tag |\n|---|\n| personal |\n", encoding="utf-8")
    (schema / "relevance-policy.md").write_text(POLICY, encoding="utf-8")


# -- remember_write: the wiki guard and the override audit ----------------------------


def test_remember_write_refuses_to_write_into_the_wiki(tmp_path: Path) -> None:
    from athenaeum.remember import remember_write

    # the wiki is a folder of raw/, so a session name can point straight into it
    (tmp_path / "raw" / "pages").mkdir(parents=True)
    (tmp_path / "wiki").symlink_to(tmp_path / "raw" / "pages")

    assert remember_write(root_store(tmp_path), "A fact.", "pages") == GUARD
    assert not list((tmp_path / "raw").rglob("*.md"))


def test_remember_write_guards_and_audits_a_surface_wiki(tmp_path: Path) -> None:
    from athenaeum.remember import remember_write

    config = _surface_config()
    root = _knowledge(tmp_path, config)
    _policy(root / "shared")
    store = facade_for(root, config)

    out = remember_write(
        store, PERSONAL, "s", wiki_location="shared", explicit_request=True, config=config
    )

    assert out.startswith("Saved to"), out
    (record,) = read_audit(store, location="shared")
    assert record["kind"] == "override"
    assert not read_audit(store)  # nothing in the default wiki's ledger


def test_remember_write_refuses_to_write_into_a_surface_wiki(tmp_path: Path) -> None:
    from athenaeum.remember import remember_write

    # a surface inside raw/, so the session folder passes the raw/ check and only the
    # wiki guard is left to refuse it
    config = _surface_config("raw/shared")
    root = _knowledge(tmp_path, config, "raw/shared")
    store = facade_for(root, config)

    assert remember_write(store, "A fact.", "shared", wiki_location="shared") == GUARD
    assert [p.name for p in (root / "raw" / "shared").iterdir()] == ["gizmo.md"]


def test_an_override_by_a_sender_who_may_not_read_is_audited(
    tmp_path: Path, issuer: Any, _no_ambient_serve_auth_env: Any
) -> None:
    grants = [g for g in GRANTS if g["to"] != "service:bot"]
    # ``compile`` is what an ``explicit_request`` takes; no ``read``
    grants += [{"to": "service:bot", "rights": ["write", "compile"], "on": "main"}]
    world = World(tmp_path, issuer, grants=grants)
    _policy(world.knowledge / "wiki")

    error, text = world.call(
        SERVICE_SUBJECT, "remember", content=PERSONAL, explicit_request=True
    )

    assert not error and text.startswith("Saved to"), text
    (record,) = read_audit(facade_for(world.knowledge, world.config))
    assert record["kind"] == "override" and record["transport"] == "http"


def test_an_override_that_cannot_be_audited_saves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``remember_write`` builds no operator itself (athenaeum#3347): a caller that may not
    read the rules and passes no ``as_operator`` is refused."""
    from athenaeum import remember, storage

    config = {"storage": {"history": "none"}}
    root = _knowledge(tmp_path, config)
    _policy(root / "wiki")
    store = facade_for(root, config)

    def may_not_read(*_args: Any, **_kwargs: Any) -> None:
        raise storage.AccessDenied("read", "wiki", "no read right")

    monkeypatch.setattr(remember, "_record_matching_override", may_not_read)
    out = remember.remember_write(store, PERSONAL, "s", explicit_request=True, config=config)

    assert out == "Error: relevance override could not be audited; nothing was saved."
    assert not list((root / "raw").rglob("*.md"))
    # A note nobody asked to keep needs no audit, so it is saved.
    assert remember.remember_write(store, PERSONAL, "s", config=config).startswith("Saved to")


# -- athenaeum serve on a surface wiki -----------------------------------------------


def _serve(
    monkeypatch: pytest.MonkeyPatch, root: Path, calls: Any = None
) -> tuple[int, Any]:
    """``athenaeum serve`` over *root*; *calls(client)* runs while it is running."""
    import athenaeum.mcp_server as mcp_mod

    real = mcp_mod.create_server
    seen: list[Any] = []

    def built(**kwargs: Any) -> Any:
        server = real(**kwargs)

        def run(*_args: object, **_kwargs: object) -> None:
            from fastmcp import Client

            async def go() -> None:
                async with Client(server) as client:
                    if calls is not None:
                        seen.append(await calls(client))

            asyncio.run(go())
            raise KeyboardInterrupt

        server.run = run
        return server

    monkeypatch.setattr(mcp_mod, "create_server", built)
    cache = str(root.parent / "cache")
    rc = main(["serve", "--path", str(root), "--cache-dir", cache])
    return rc, seen[0] if seen else None


async def _recall_and_list(client: Any) -> dict[str, tuple[bool, str]]:
    out = {}
    for tool, args in (
        ("recall", {"query": "gizmo"}),
        ("enumerate_entities", {"entity_type": "note"}),
    ):
        result = await client.call_tool(tool, args, raise_on_error=False)
        out[tool] = (result.is_error, "".join(c.text for c in result.content))
    return out


def test_serve_reads_the_surface_wiki_it_was_pointed_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge(tmp_path, _surface_config())
    monkeypatch.setenv("KNOWLEDGE_WIKI_PATH", str(root / "shared"))

    rc, out = _serve(monkeypatch, root, _recall_and_list)

    assert rc == 0
    for tool, (error, text) in out.items():
        assert not error and "Gizmo Page" in text, (tool, text)


def test_a_local_server_refuses_to_read_a_wiki_outside_the_corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge(tmp_path, _surface_config(policy=OFF))
    monkeypatch.setenv("KNOWLEDGE_WIKI_PATH", str(root / "shared"))

    rc, out = _serve(monkeypatch, root, _recall_and_list)

    assert rc == 0
    for tool, (error, text) in out.items():
        assert error and "refused" in text, (tool, text)
        assert "Gizmo Page" not in text


def test_serve_refuses_a_surface_that_is_not_directly_under_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _knowledge(tmp_path, _surface_config("a/shared"), "a/shared")
    monkeypatch.setenv("KNOWLEDGE_WIKI_PATH", str(root / "a" / "shared"))

    assert _serve(monkeypatch, root)[0] == 1

    err = capsys.readouterr().err
    (line,) = [x for x in err.splitlines() if x.startswith("[storage]")]
    assert "is not directly under the knowledge root" in line


@pytest.mark.parametrize("target", ["inside", "outside"])
def test_serve_says_that_a_linked_wiki_is_a_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
) -> None:
    root = tmp_path / "knowledge"
    (root / "raw").mkdir(parents=True)
    pages = root / "pages" if target == "inside" else tmp_path / "pages"
    pages.mkdir()
    (root / "wiki").symlink_to(pages)

    assert _serve(monkeypatch, root)[0] == 1

    err = capsys.readouterr().err
    (line,) = [x for x in err.splitlines() if x.startswith("[storage]")]
    assert f"{root.resolve() / 'wiki'} is a link" in line


# -- every tool uses the server's store -----------------------------------------------


class _Seen(Exception):
    pass


#: tool, its arguments, and the function it hands its store to (first argument).
_HANDS_ITS_STORE_TO = [
    ("entity_schema", {}, "athenaeum.mcp_server", "resolve_entity_classes_cached"),
    ("relevance_policy", {}, "athenaeum.relevance_policy_file", "load_relevance_policy"),
    (
        "set_capture_rule",
        {"verdict": "never", "tag": "personal"},
        "athenaeum.relevance_policy_edit",
        "apply_rule_edit",
    ),
    (
        "enumerate_entities",
        {"entity_type": "person"},
        "athenaeum.mcp_server",
        "_enumerate_entities",
    ),
    ("list_pending_decisions", {}, "athenaeum.decisions", "list_pending_decisions_page"),
    ("queue_digest", {}, "athenaeum.decision_digest", "queue_digest"),
    ("list_axiom_audit", {}, "athenaeum.axiom_governance", "list_axiom_audit"),
    (
        "scan_retraction_cascade",
        {},
        "athenaeum.retraction_cascade",
        "scan_retraction_cascade",
    ),
    ("remember", {"content": "A fact."}, "athenaeum.mcp_server", "remember_write"),
    (
        "resolve_question",
        {"id": "q", "answer": "yes"},
        "athenaeum.decision_answers",
        "write_and_apply_decision_answer",
    ),
]


@pytest.mark.parametrize(
    ("tool", "args", "module", "function"),
    _HANDS_ITS_STORE_TO,
    ids=[case[0] for case in _HANDS_ITS_STORE_TO],
)
def test_a_tool_uses_the_servers_store_and_not_the_callers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    args: dict[str, Any],
    module: str,
    function: str,
) -> None:
    from athenaeum.mcp_server import create_server

    (tmp_path / "wiki").mkdir()
    (tmp_path / "raw").mkdir()
    callers = root_store(tmp_path)
    server = create_server(callers, cache_dir=tmp_path.parent / f"{tmp_path.name}-cache")
    stores: list[Any] = []

    def spy(store: Any, *_args: Any, **_kwargs: Any) -> Any:
        stores.append(store)
        raise _Seen

    fn = asyncio.run(server.get_tool(tool)).fn
    monkeypatch.setattr(importlib.import_module(module), function, spy)
    if tool == "resolve_question":
        answers = importlib.import_module("athenaeum.decision_answers")
        monkeypatch.setattr(answers, "preflight_question", lambda *_a: (True, "", ""))

    with pytest.raises(_Seen):
        fn(**args)

    assert stores == [server.store]
    assert server.store is not callers


# -- what a remote caller is shown of the server's paths ------------------------------


def _queues(knowledge: Path, outside: Path) -> tuple[str, str]:
    from athenaeum.pending_merges import write_pending_merge

    inside = str(knowledge / "wiki" / "open-widget.md")
    away = str(outside / "secret-folder" / "elsewhere.md")
    write_pending_merge(
        knowledge / "wiki" / "_pending_merges.md",
        merge_target_name="Widget",
        sources=[inside, away],
        rationale="Both describe the widget.",
        draft_merged_body="The widget record.",
        confidence=0.9,
        store=root_store(knowledge),
    )
    (knowledge / "wiki" / "_pending_questions.md").write_text(
        "# Pending Questions\n\n"
        f'## [2026-04-20] Entity: "Widget" (from {inside})\n'
        "- [ ] Is the widget open?\n"
        "**Conflict type**: principled\n"
        "**Description**: Two pages differ.\n",
        encoding="utf-8",
    )
    return inside, away


@pytest.mark.parametrize(
    "tool", ["list_pending_merges", "list_pending_decisions", "list_pending_questions"]
)
def test_a_remote_caller_is_not_shown_the_paths_of_the_path_fields(
    tmp_path: Path, issuer: Any, _no_ambient_serve_auth_env: Any, tool: str
) -> None:
    # the decisions listing writes its ledgers, so the reader holds more than ``read``
    grants = [*GRANTS, {"to": "service:bot", "rights": ALL_RIGHTS, "on": "main"}]
    world = World(tmp_path, issuer, grants=grants)
    _queues(world.knowledge, tmp_path / "outside")

    error, text = world.call(SERVICE_SUBJECT, tool)

    assert not error, text
    assert "wiki/open-widget.md" in text
    assert "secret-folder" not in text
    if tool != "list_pending_questions":
        assert "elsewhere.md" in text
        for server_path in (tmp_path, tmp_path.resolve()):
            assert str(server_path) not in text
    json.loads(text)


#: Text of one item that a looser rewrite changed because of another item.
TEXTS = (
    "Is a/e or/else fine?",
    "See sessions/entry.md for it.",
    "either (/or) is fine",
    "Read https://example.org/e/entry.md (/e) first.",
)


def test_the_text_of_an_item_is_left_as_it_was_written(
    tmp_path: Path, issuer: Any, _no_ambient_serve_auth_env: Any
) -> None:
    from athenaeum.pending_merges import write_pending_merge

    world = World(tmp_path, issuer)
    for number, text in enumerate(TEXTS):
        write_pending_merge(
            world.knowledge / "wiki" / "_pending_merges.md",
            merge_target_name=f"Widget {number}",
            sources=["/e", f"/or/{number}.md"] if number == 0 else [f"/away/{number}.md"],
            rationale=text,
            draft_merged_body="(/away/1.md) is another item's source.",
            confidence=0.9,
            store=root_store(world.knowledge),
        )

    error, text = world.call(SERVICE_SUBJECT, "list_pending_merges", full_body=True)

    assert not error, text
    items = json.loads(text)
    assert [item["rationale"] for item in items] == list(TEXTS)
    assert items[0]["sources"] == ["e", "0.md"]
    # one item's path does not change another item's text
    assert items[0]["draft_merged_body"] == "(/away/1.md) is another item's source."
    assert items[1]["draft_merged_body"] == "(1.md) is another item's source."


def test_a_local_caller_still_gets_the_paths_as_queued(tmp_path: Path) -> None:
    world = World(tmp_path, None, http=False)
    inside, away = _queues(world.knowledge, tmp_path / "outside")

    error, text = world.call_local("list_pending_merges")

    assert not error, text
    assert inside in text and away in text
