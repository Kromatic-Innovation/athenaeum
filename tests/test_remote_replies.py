# SPDX-License-Identifier: Apache-2.0
"""No reply of the server to a caller who may see no private value holds a stored address.

The tools, resources and prompts come from the server. One without a call in ``CALLS``
fails :func:`test_every_tool_is_called_here`.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.remote_policy import build_remote_policy
from athenaeum.storage import load_config
from tests.privacy_support import MAPPED, PERSON_UID, opened, seed, without_ids
from tests.test_queue_privacy import _queue_with, _server

ADDRESS = "eva.quill@home.example.com"
PHONE = "+44 20 7946 0958"

#: What each tool is asked. ``{id}`` is the id of a waiting item of its kind, as shown.
CALLS: dict[str, list[dict[str, Any]]] = {
    "recall": [{"query": q} for q in ("marmalade", "Ada Quill", "email", "never", "pending")],
    "entity_schema": [{}],
    "relevance_policy": [{}],
    "set_capture_rule": [
        {"verdict": "never", "type": "person"},
        {"verdict": "sometimes", "type": "person"},
        {"verdict": "never", "subject_uid": "a|b"},
        {"verdict": "route", "type": "person", "store": "nowhere"},
        {},
    ],
    "enumerate_entities": [
        {"entity_type": "person"},
        {"entity_type": "person", "fields": ["emails", "sources"]},
        {"entity_type": "concept", "fields": ["name", "phones", "sources", "description"]},
        {"entity_type": "nothing"},
    ],
    "remember": [{"content": "Ada Quill reads."}, {"content": ""}, {}],
    "list_pending_questions": [{}, {"limit": 1}, {"offset": -1}],
    "resolve_question": [{"id": "{id}", "answer": "?"}, {"id": "nope", "answer": "yes"}],
    "raise_decision": [{"question": "Is it?", "context": "Ada Quill"}, {"question": ""}, {}],
    "list_pending_merges": [{}, {"full_body": True}],
    "list_pending_decisions": [{}, {"limit": 1}, {"limit": -5}],
    "queue_digest": [{}],
    "read_entity": [
        {"uid": PERSON_UID, "entity_class": "person"},
        {"uid": "nope", "entity_class": "person"},
        {"uid": PERSON_UID, "entity_class": "nothing"},
        {},
    ],
    "list_axiom_audit": [{}],
    "scan_retraction_cascade": [{}],
    "calibration_summary": [{}],
    "review_audit_item": [{"id": "nope", "human_verdict": "agree"}],
    "resolve_merge": [{"id": "{id}", "decision": "maybe"}, {"id": "nope", "decision": "reject"}],
}
LISTED_BY = {"resolve_question": "list_pending_questions", "resolve_merge": "list_pending_merges"}


SERVERS: dict[str, dict[str, Any]] = {
    "http": {"transport": "http"},
    "http-remote-profile": {
        "transport": "http",
        "remote_policy": build_remote_policy(profile="remote", sensitive_reads=False),
    },
    "local-no-sensitive-reads": {"remote_policy": build_remote_policy(sensitive_reads=False)},
}


def _values_everywhere(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The address in every file of the store a tool other than the page readers uses."""
    from athenaeum.relevance_policy_edit import apply_rule_edit, file_rule_edit_proposal

    _queue_with(root, ADDRESS, monkeypatch, old=True)
    (root / "wiki" / "long.md").write_text("---\nuid: aaaa0007\ntype: concept\nname: L\n---\n")
    with opened(root) as store:
        apply_rule_edit(store, "never", "person", None, ADDRESS, transport="stdio")
        file_rule_edit_proposal(store, "never", None, None, f"x {ADDRESS}", rationale=ADDRESS)
    (root / "vault").mkdir(exist_ok=True)
    (root / "vault" / f"{PERSON_UID}-ada-quill-contact.md").write_text(
        f"---\nuid: {PERSON_UID}\ntype: pii\nname: Ada Quill\nemails:\n- {ADDRESS}\n---\n"
    )
    row = {"slug": "ada", "action": "promote", "reason": f"{ADDRESS} {PHONE}", "by": ADDRESS}
    (root / "wiki" / "_axiom_governance.jsonl").write_text(
        json.dumps({**row, "at": "2026-01-01T00:00:00Z"}) + "\n"
    )
    flagged = {"merge_id": "0" * 12, "canonical_slug": "ada", "retracted_ref": ADDRESS}
    monkeypatch.setattr(
        "athenaeum.retraction_cascade.scan_retraction_cascade", lambda *a, **k: [flagged]
    )


#: Notes no compile has read yet, by name below ``raw/``. The address stands in the text, in
#: each kind of field, and in a file name.
UNCOMPILED = {
    "claude-session/20260101T000000Z-aabbccdd.md": f"Eva likes marmalade, {ADDRESS}, {PHONE}.",
    "remote-session/20260101T000000Z-aabbccde.md": (
        f"---\nname: Eva {ADDRESS}\ntags: ['{ADDRESS}']\naliases: ['{PHONE}']\n"
        f"emails: ['{ADDRESS}']\n---\nmarmalade\n"
    ),
    "auto-memory/scope/plain.md": (
        f"---\nuid: aaaa0009\nname: Kettle\ntype: concept\ndescription: '{ADDRESS} marmalade'\n"
        f"phones: [442079460958]\nsources: [{{claim: 'at {ADDRESS}'}}]\n---\nThe kettle.\n"
    ),
    f"auto-memory/scope/{ADDRESS}.md": "---\nname: Pan\ntype: concept\n---\nmarmalade pan\n",
}


def _with_uncompiled(root: Path, cache: Path) -> None:
    for name, text in UNCOMPILED.items():
        path = root / "raw" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _index(root, cache)


def _roots(root: Path) -> Any:
    from athenaeum.storage import resolve_indexed_surfaces

    return resolve_indexed_surfaces(root, load_config(root))


def _index(root: Path, cache: Path) -> None:
    """As a run leaves it, with this machine's list of what it found about the notes."""
    from athenaeum.search import get_backend
    from athenaeum.stuck_ledger import start_private_list

    config, roots = load_config(root), _roots(root)
    with opened(root) as store:
        start_private_list(store)
        get_backend("fts5").build_index(store, cache, indexed_roots=roots, config=config)


def _said(server: Any, tool: str, arguments: dict[str, Any]) -> str:
    """The whole reply of *tool*, or the error."""

    async def go() -> str:
        result = await server.call_tool(tool, arguments)
        texts = [str(getattr(block, "text", block)) for block in result.content]
        return json.dumps(result.structured_content, ensure_ascii=False) + "\n".join(texts)

    try:
        return asyncio.run(go())
    except Exception as exc:  # noqa: BLE001 - what the caller is told
        return f"error: {exc}"


def _names(server: Any) -> set[str]:
    return {tool.name for tool in asyncio.run(server.list_tools())}


def test_every_tool_is_called_here(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    served = {name: _names(_server(root, tmp_path / "c", **of)) for name, of in SERVERS.items()}
    assert set().union(*served.values()) == set(CALLS)
    for of in SERVERS.values():  # the first of these needs calls here too
        server = _server(root, tmp_path / "c", **of)
        for listing in ("list_resources", "list_resource_templates", "list_prompts"):
            assert list(asyncio.run(getattr(server, listing)())) == [], listing


@pytest.mark.parametrize("name", SERVERS)
def test_no_reply_holds_a_stored_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    _values_everywhere(root, monkeypatch)
    _with_uncompiled(root, tmp_path / "cache")
    served = {"search_backend": "fts5", "indexed_roots": _roots(root)}
    server = _server(root, tmp_path / "cache", **served, **SERVERS[name])
    assert "[uncompiled]" in _said(server, "recall", {"query": "marmalade"})
    policy = root / "wiki" / "_schema" / "relevance-policy.md"
    good = policy.read_text()
    assert ADDRESS in good
    broken = good.replace("| never |", f"| {ADDRESS} |").replace("| person |", f"| {PHONE} |")
    assert broken != good
    found = []
    marked = set()
    for text in (good, broken):
        policy.write_text(text)
        for tool in sorted(_names(server)):
            for arguments in CALLS[tool]:
                if "{id}" in arguments.values():
                    listed = asyncio.run(server.call_tool(LISTED_BY[tool], {}))
                    items = listed.structured_content
                    first = (items.get("items") or items.get("result"))[0]
                    arguments = {**arguments, "id": first["id"]}
                said = _said(server, tool, arguments)
                if "value withheld" in said:
                    marked.add(tool)
                for value in (ADDRESS, "eva.quill", PHONE, PHONE[-9:], "442079460958"):
                    if value in said:
                        at = said.index(value)
                        found.append((tool, arguments, said[max(0, at - 120) : at + 60]))
                        break
    assert found == [], '\n'.join(map(str, found))
    assert marked >= {
        "relevance_policy", "list_pending_questions", "list_pending_merges",
        "list_pending_decisions", "list_axiom_audit", "scan_retraction_cascade", "recall",
        "enumerate_entities",
    }  # fmt: skip
    for tool in asyncio.run(server.list_tools()):
        assert ADDRESS not in f"{tool.description} {tool.parameters}"
    assert ADDRESS not in str(server.instructions)


def test_a_tool_nobody_thought_of_is_masked(tmp_path: Path) -> None:
    server = _server(seed(tmp_path / "k", MAPPED), tmp_path / "c", **SERVERS["http"])

    @server.tool()
    def later() -> dict[str, Any]:
        return {"rows": [{"note": f"ask {ADDRESS}", ADDRESS: 1}], "ok": True}

    @server.tool()
    def broken() -> str:
        from fastmcp.exceptions import ToolError

        raise ToolError(f"no such thing: {ADDRESS}")

    for tool in ("later", "broken"):
        said = _said(server, tool, {})
        assert ADDRESS not in said and "value withheld" in said


def _blocks(server: Any, query: str) -> str:
    """What `recall` says, without the words of the query it repeats."""
    said = asyncio.run(server.call_tool("recall", {"query": query})).content[0].text
    return str(said).replace(query, "<query>")


@pytest.mark.parametrize("backend", ["fts5", "keyword"])
@pytest.mark.parametrize("name", SERVERS)
def test_a_search_says_nothing_about_a_value_in_a_note_not_compiled_yet(
    tmp_path: Path, name: str, backend: str
) -> None:
    """The same hits, order, scores and text, whichever of two addresses the notes hold."""
    other = "bob.marsh@work.example.org"
    replies = []
    for number, holds in enumerate((ADDRESS, other)):
        root = seed(tmp_path / str(number) / "k", MAPPED)
        cache = tmp_path / str(number) / "cache"
        for at, text in UNCOMPILED.items():
            path = root / "raw" / at.replace(ADDRESS, holds)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text.replace(ADDRESS, holds))
        _index(root, cache)
        served = {"search_backend": backend, "indexed_roots": _roots(root)}
        server = _server(root, cache, **served, **SERVERS[name])
        asked = [ADDRESS, "eva.quill", "quill", "home.example.com", PHONE, "7946", "zoe@x.example"]
        asked += ["marmalade", f"marmalade {ADDRESS}", "kettle", "pan", "Eva", f"Eva {ADDRESS}"]
        replies.append([_blocks(server, query) for query in asked])
        listing = CALLS["enumerate_entities"][2]
        replies[-1].append(_said(server, "enumerate_entities", listing))
        assert "Kettle" in replies[-1][-1]
        assert backend == "keyword" or "[uncompiled]" in replies[-1][7]
        here = _server(root, cache, **served)
        assert backend == "keyword" or holds in _blocks(here, "marmalade")
    assert replies[0] == replies[1]


def test_the_index_of_a_note_follows_the_rules(tmp_path: Path) -> None:
    """The row a remote caller searches follows the rules in effect, with no edit of the note."""
    import sqlite3

    from athenaeum import search

    root, cache = seed(tmp_path / "k", MAPPED), tmp_path / "cache"
    note = root / "raw" / "claude-session" / "20260101T000000Z-aabbccdd.md"
    note.parent.mkdir()
    note.write_text(f"Eva: {ADDRESS}, 14 Rookery Lane.")

    def rows() -> str:
        with sqlite3.connect(cache / "wiki-index.db") as index:
            return str(index.execute("SELECT body FROM wiki_shown").fetchall())

    _index(root, cache)
    assert ADDRESS not in rows() and "Rookery" not in rows()
    hashed = search._index_hash(b"x", "x", rules=b"a")
    assert hashed != search._index_hash(b"x", "x", rules=b"b") != search._index_hash(b"x", "x")


def test_names_of_notes_are_told_as_a_rule() -> None:
    import random

    from athenaeum.storage import tellable_name, without_values

    tellable, random_ = tellable_name(MAPPED), random.Random(4)
    names = [
        f"remote-session/2026{m:02}{d:02}T{random_.randrange(240000):06}Z-{n:08x}.md"
        for m in range(1, 13) for d in (1, 15, 28)
        for n in (random_.getrandbits(32), int(f"{random_.randrange(10**8):08}", 16))
    ]  # fmt: skip
    assert [n for n in names if not tellable(n)] == []
    saved = [f"Saved to raw/{name}" for name in names]
    assert [without_values(text, MAPPED) for text in saved] == saved
    assert not tellable(f"auto-memory/x/{ADDRESS}.md")


def test_a_note_not_compiled_yet_is_embedded_without_its_values() -> None:
    from athenaeum.search import VectorBackend

    documents: list[str] = []

    class Collection:
        def add(self, ids: Any, documents: Any, metadatas: Any, seen: Any = documents) -> None:
            seen.extend(documents)

    text = f"Eva likes marmalade, {ADDRESS}."
    rows = [(n, Path(n), "", text, {}, ("", "")) for n in ("a.md", "claude-session/a.md")]
    VectorBackend()._add_records(Collection(), rows, MAPPED, {"claude-session"})
    assert ADDRESS in documents[0]
    assert ADDRESS not in documents[1] and "marmalade" in documents[1]


@pytest.mark.parametrize("name", [*SERVERS, "owner"])
def test_a_note_a_page_rule_picks_is_not_shown_without_an_access_policy(
    tmp_path: Path, name: str
) -> None:
    from tests.test_page_rules import LABEL_RULE, config

    root, cache = seed(tmp_path / "k", config(LABEL_RULE)), tmp_path / "cache"
    for number, label in enumerate(("personal", "internal")):
        for folder in ("claude-session", "auto-memory/scope"):
            path = root / "raw" / folder / f"20260101T00000{number}Z-aabbccd{number}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            head = f"uid: bbbb000{number}\nname: Zz {label}\ntype: concept\naccess: {label}"
            path.write_text(f"---\n{head}\n---\nmarmalade\n")
    _index(root, cache)
    served = {"search_backend": "fts5", "indexed_roots": _roots(root)}
    server = _server(root, cache, **served, **SERVERS.get(name, {}))
    asked = {"entity_type": "concept"}
    for said in (_blocks(server, "marmalade"), _said(server, "enumerate_entities", asked)):
        assert "Zz internal" in said
        assert ("Zz personal" in said) is (name == "owner")


def test_a_note_saved_over_http_is_never_a_memory(tmp_path: Path) -> None:
    """Pages made from memories put notes side by side; such a note is compiled by itself."""
    from athenaeum.intake import discover_auto_memory_files

    root = seed(tmp_path / "k", MAPPED)
    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    memory = "---\nname: Kettle\ndescription: kettle\ntype: feedback\n---\nThe kettle is red.\n"
    (folder / "feedback_kettle.md").write_text(memory)
    server = _server(root, tmp_path / "cache", **SERVERS["http"])
    for source in (None, "auto-memory", "auto-memory/scope", "scope", "../auto-memory/scope"):
        said = {"content": memory, **({} if source is None else {"source": source})}
        assert "Saved to raw/remote-session/" in _said(server, "remember", said)
    with opened(root) as store:
        found = discover_auto_memory_files(store, load_config(root), reader=store.content_reader())
    assert [file.path.name for file in found] == ["feedback_kettle.md"]


def test_the_records_of_a_run_hold_no_value(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from athenaeum.drops import record_drop
    from athenaeum.merge_provenance import default_merge_provenance_path
    from athenaeum.quarantine import quarantine_file
    from athenaeum.retraction_cascade import scan_retraction_cascade
    from athenaeum.stuck_ledger import write_stuck_ledger

    street = "14 Rookery Lane"
    text = f"The note says {ADDRESS}, {PHONE} and {street}."
    root = seed(tmp_path / "k", MAPPED)
    raw = root / "raw" / "sessions" / "20260101T000000Z-aabbccdd.md"
    raw.write_text("x")
    note = SimpleNamespace(path=raw, source="sessions", ref=f"sessions/{raw.name}")
    with opened(root) as store:
        rule = {"stage": "other", "reason": text, "run_id": "r"}
        record_drop(store, raw_ref=note.ref, content=text, **rule)
        entry = {"last_error_detail": text, "no_model": {"detail": text}, "failures": 1}
        write_stuck_ledger(store, {note.ref: entry})
        bound = {"bound": "bytes", "detail": text, "violations": 3}
        tried = [{"attempt": 1, "detail": text}]
        quarantine_file(note, wiki_store=store, raw_store=store, attempts=tried, **bound)
        merged = {"merge_id": "0" * 12, "canonical_slug": "ada", "source_paths": ["obs-1"]}
        default_merge_provenance_path(root / "wiki").write_text(json.dumps(merged) + "\n")
        log = root / "vault" / "supersessions.jsonl"
        log.parent.mkdir(exist_ok=True)
        row = {"obs_id": "obs-1", "retracts": "obs-1", "reason": text, "at": "2026-01-01"}
        log.write_text(json.dumps(row) + "\n")
        flagged = scan_retraction_cascade(store, root / "vault", supersession_path=log)
    assert len(flagged) == 1
    names = ("_drops.jsonl", "_stuck_files.json", "_quarantine.jsonl", "_pending_retractions.jsonl")
    for name in names:
        kept = (root / "wiki" / name).read_text()
        assert "The note says" in kept and "sensitive:contact-details" in kept, name
        left = without_ids(kept)
        assert not [v for v in (ADDRESS, PHONE, street, "7946") if v in left], name


@pytest.mark.parametrize("name", [*SERVERS, "owner"])
def test_a_note_with_a_stricter_label_is_not_shown_without_an_access_policy(
    tmp_path: Path, name: str
) -> None:
    from tests.test_stricter_raw_served import LABELS

    labels = {**MAPPED, "privacy": {"labels": {**LABELS, "private_part": {"store": "vault"}}}}
    root, cache = seed(tmp_path / "k", labels), tmp_path / "cache"
    says = ("access: confidential", "access: internal", "metadata: {access: confidential}")
    for number, line in enumerate(says):
        path = root / "raw" / "claude-session" / f"20260101T00000{number}Z-aabbccd{number}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        label = ("confidential", "internal", "inside")[number]
        head = f"uid: bbbb000{number}\nname: Zz {label}\ntype: concept\n{line}"
        path.write_text(f"---\n{head}\n---\nmarmalade\n")
    _index(root, cache)
    served = {"search_backend": "fts5", "indexed_roots": _roots(root)}
    server = _server(root, cache, **served, **SERVERS.get(name, {}))
    asked = {"entity_type": "concept"}
    for said in (_blocks(server, "marmalade"), _said(server, "enumerate_entities", asked)):
        assert "Zz internal" in said
        assert ("Zz confidential" in said) is ("Zz inside" in said) is (name == "owner")


#: Ways a raw file says it is kept private, each in a store that keeps the type "staff-file"
#: and the label "personal" private.
PRIVATE_HEADS = {
    "a type in a list": "type: [staff-file]\nname: Zz",
    "a type in metadata": "name: Zz\nmetadata: {type: staff-file}",
    "a type in a row of metadata": "name: Zz\ntype: concept\nmetadata: {type: Staff-File}",
    "a type in a second block": "type: concept\nname: Zz\n---\n\n---\ntype: staff-file",
}


@pytest.mark.parametrize("folder", ["claude-session", "auto-memory/scope"])
@pytest.mark.parametrize("name", [*SERVERS, "owner"])
def test_every_way_to_say_private_counts_without_an_access_policy(
    tmp_path: Path, name: str, folder: str
) -> None:
    from tests.test_page_rules import LABEL_RULE, TYPE_RULE, config

    root, cache = seed(tmp_path / "k", config(LABEL_RULE, TYPE_RULE)), tmp_path / "cache"
    files = {
        f"20260101T00000{n}Z-aabbccd{n}.md": f"---\nuid: bbbb000{n}\n{head}\n---\nmarmalade{n}\n"
        for n, head in enumerate((*PRIVATE_HEADS.values(), "type: concept\nname: Open"))
    }
    files["rows.jsonl"] = '{"type": "staff-file", "name": "Zz", "text": "marmalade7"}\n'
    for file, text in files.items():
        path = root / "raw" / folder / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _index(root, cache)
    served = {"search_backend": "fts5", "indexed_roots": _roots(root)}
    server = _server(root, cache, **served, **SERVERS.get(name, {}))
    found = {n for n in (0, 1, 2, 3, 4, 7) if "[uncompiled]" in _blocks(server, f"marmalade{n}")}
    assert found >= {0, 1, 2, 3, 4} if name == "owner" else found == {4}
    listed = "".join(
        _said(server, "enumerate_entities", {"entity_type": kind})
        for kind in ("concept", "staff-file")
    )
    assert "bbbb0004" in listed
    assert name == "owner" or not [n for n in range(4) if f"bbbb000{n}" in listed]


@pytest.mark.parametrize("backend", ["fts5", "keyword"])
@pytest.mark.parametrize("name", [*SERVERS, "owner"])
def test_a_note_whose_uid_is_a_value_is_left_out(tmp_path: Path, name: str, backend: str) -> None:
    root, cache = seed(tmp_path / "k", MAPPED), tmp_path / "cache"
    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    (folder / "a.md").write_text(f"---\nuid: {ADDRESS}\ntype: concept\nname: K\n---\nmarmalade\n")
    linked = f"uid: aaaa0009\ntype: concept\nname: Pan\nsources: [{{uid: '{ADDRESS}'}}]"
    (folder / "b.md").write_text(f"---\n{linked}\n---\nmarmalade\n")
    _index(root, cache)
    served = {"search_backend": backend, "indexed_roots": _roots(root)}
    server = _server(root, cache, **served, **SERVERS.get(name, {}))
    asked = {"entity_type": "concept", "fields": ["sources"]}
    said = _blocks(server, "marmalade") + _said(server, "enumerate_entities", asked)
    assert "aaaa0009" in said and (ADDRESS in said) is (name == "owner")
