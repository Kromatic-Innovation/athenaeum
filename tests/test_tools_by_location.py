# SPDX-License-Identifier: Apache-2.0
"""The read tools of the server, over a store that keeps pages in two locations.

One caller may read the main location only, another only the second one, the owner both.
Each is answered from the pages they may read, in the text, the counts and the order.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import access, storage
from athenaeum.decisions import list_pending_decisions
from athenaeum.request_context import acting_as
from athenaeum.storage import local
from tests.test_access_serve_policy import (
    ALL_RIGHTS,
    MAIN,
    SERVICE_SUBJECT,
    World,
    make_knowledge,
)
from tests.test_mcp_oauth_resource_server import (
    ALLOWED_SUBJECT,
    ISSUER,
    STRANGER_SUBJECT,
    _FakeIssuer,
)
from tests.test_mcp_oauth_resource_server import (
    issuer as _issuer_fixture,
)

issuer = _issuer_fixture

#: Every page, note and item about the second location holds this word, and no other does.
SIDE = "HERON"
MAIN_READER, SIDE_READER, OWNER = ALLOWED_SUBJECT, SERVICE_SUBJECT, STRANGER_SUBJECT

PRINCIPALS: dict[str, Any] = {
    "version": 2,
    "people": [
        {"id": "remote", "label": "R", "identities": [{"iss": ISSUER, "sub": MAIN_READER}]},
        {"id": "side", "label": "S", "identities": [{"iss": ISSUER, "sub": SIDE_READER}]},
        {"id": "operator", "label": "O", "identities": [{"iss": ISSUER, "sub": OWNER}]},
    ],
}


def _page(folder: Path, uid: str, name: str, body: str, kind: str, **fields: Any) -> Path:
    meta = {"uid": uid, "type": kind, "name": name, "created": "2026-01-01", **fields}
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uid}-{name.lower().replace(' ', '-')}.md"
    path.write_text(f"---\n{yaml.safe_dump(meta, sort_keys=False)}---\n\n# {name}\n\n{body}\n")
    return path


def _config(backend: str = "fts5", main_rights: tuple[str, ...] = ("read",)) -> dict[str, Any]:
    return {
        "storage": {
            "history": "none",
            "adapters": {
                "side": {
                    "backing_store": "markdown",
                    "surface_root": "side",
                    "corpus_policy": {"embedded": True, "recallable": True},
                }
            },
            "mapping": {"journal": "side"},
        },
        "search_backend": backend,
        "access": {
            "version": 2,
            "contact_details": "readable",
            "operator": "operator",
            "stores": {"main": {"location": MAIN}, "second": {"location": "side"}},
            "grants": [
                {"to": "owner", "rights": ALL_RIGHTS, "on": ["main", "second"]},
                {"to": "person:remote", "rights": list(main_rights), "on": "main"},
                {"to": "person:side", "rights": ["read"], "on": "second"},
            ],
        },
    }


class Store(World):
    """:class:`World` over two locations, indexed, with the pages *fill* adds."""

    def __init__(
        self, tmp_path: Path, token_issuer: _FakeIssuer, fill: Any = None, **config: Any
    ) -> None:
        from athenaeum.librarian import reindex

        self.config = _config(**config)
        self.knowledge = make_knowledge(tmp_path, PRINCIPALS)
        (self.knowledge / "athenaeum.yaml").write_text(yaml.safe_dump(self.config))
        self.wiki, self.side = self.knowledge / "wiki", self.knowledge / "side"
        self.main_page = _page(self.wiki, "aaaa0001", "Jane Doe", "Keeps the lamp.", "person")
        self.side_page = _page(self.side, "bbbb0001", "Heron Diary", f"{SIDE} text.", "journal")
        self.cache, self.issuer = tmp_path / "cache", token_issuer
        if fill is not None:
            fill(self)
        with acting_as(access.context.cli()), access.authorizing():
            self.store = storage.facade_for(self.knowledge, self.config)
            reindex(self.store, cache_dir=self.cache, config=self.config)
        self._serve()

    def _serve(self) -> None:
        from athenaeum.mcp_server import create_server
        from tests.test_mcp_oauth_resource_server import _serve_auth

        assert self.issuer is not None
        subjects = frozenset({MAIN_READER, SIDE_READER, OWNER})
        with acting_as(access.context.serve()), access.authorizing():
            self.store = storage.facade_for(self.knowledge, self.config)
            self.server = create_server(
                self.store,
                cache_dir=self.cache,
                config=self.config,
                search_backend=self.config["search_backend"],
                indexed_roots=storage.resolve_indexed_surfaces(self.knowledge, self.config),
                transport="http",
                serve_auth=_serve_auth(allowed_identities=subjects),
                jwks_http_client=self.issuer.http_client(),
            )
            self.app = self.server.http_app(path="/mcp")

    def ask(self, sub: str, tool: str, **args: Any) -> Any:
        failed, text = self.call(sub, tool, **args)
        assert not failed, text
        try:
            return json.loads(text)
        except ValueError:
            return text


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    from athenaeum.entity_schema import clear_entity_class_cache

    local._reset_store_locations()
    clear_entity_class_cache()
    yield
    local._reset_store_locations()
    clear_entity_class_cache()


# -- the review queue ----------------------------------------------------------------


def _raise_items(world: Store) -> None:
    """One item of each kind the engine writes, about main pages, side pages and both."""
    from athenaeum.answers import raise_pending_question
    from athenaeum.axiom_governance import record_promotion
    from athenaeum.calibration import sample_tier_decision
    from athenaeum.models import EscalationItem
    from athenaeum.pending_merges import write_pending_merge
    from athenaeum.tiers import attach_contradiction_writeback_copy, tier4_escalate

    wiki, main, side = world.wiki, world.main_page, world.side_page
    second = _page(wiki, "aaaa0002", "John Roe", "Rows a boat.", "person")
    questions = wiki / "_pending_questions.md"
    with acting_as(access.context.cli()), access.authorizing():
        store = storage.facade_for(world.knowledge, world.config)

        def update(page: Path, name: str, words: str) -> EscalationItem:
            item = EscalationItem(f"notes/{name}.md", name, "principled", f"{words} disagrees")
            attach_contradiction_writeback_copy(
                item, existing_path=page, store=store, observations=words, existing_body=words
            )
            return item

        items = [
            update(main, "Jane Doe", "LAMP"),
            update(side, "Heron Diary", SIDE),
            EscalationItem("notes/c.md", "Lamp Log", "principled", "LOG kept", page_type="person"),
            EscalationItem("notes/d.md", "New Log", "principled", f"{SIDE} b", page_type="journal"),
            # Names no page the engine can place.
            EscalationItem("notes/e.md", "Jane Doe", "name_collision", f"like {SIDE} c"),
            EscalationItem(
                f"comparator:{main.stem}+{second.stem}", "PAIR", "ambiguous", "same person?"
            ),
            EscalationItem(
                f"comparator:{main.stem}+{side.stem}", "PAIR", "ambiguous", f"same as {SIDE}?"
            ),
        ]
        for item in items:
            tier4_escalate([item], questions, config=world.config, store=store)
        raise_pending_question(questions, "Which?", f"{SIDE} from an agent", entity="Jane Doe")
        for sources, words in (([main, second], "BOAT"), ([main, side], SIDE)):
            write_pending_merge(
                wiki / "_pending_merges.md",
                merge_target_name=f"{words.lower()}-page",
                sources=[str(p) for p in sources],
                rationale=f"{words} on both",
                draft_merged_body=f"{words} merged",
                confidence=0.9,
                store=store,
            )
        config = {"librarian": {"audit_sample_rate_t1_rejects": 1.0}}
        for n, (page, words) in enumerate(((main, "WICK"), (side, SIDE))):
            sample_tier_decision(
                store,
                tier="T1",
                verdict="reject",
                proposal_id=f"{n}" * 12,
                reason=f"{words} reason",
                config=config,
                sources=[str(page)],
            )
        for page in (main, side):
            record_promotion(store, slug=page.stem, reason=f"{page.stem} holds", by="t")


@pytest.fixture
def queue(tmp_path: Path, issuer: _FakeIssuer) -> Store:
    world = Store(tmp_path, issuer, _raise_items)
    path = world.wiki / "_pending_questions.md"
    path.write_text(path.read_text() + "\n---\n\n" + _question_about(world.side_page))
    return world


def _question_about(page: Path) -> str:
    """A question as written before the location was stamped on it."""
    return (
        '## [2026-01-02] Entity: "Old Item" (from notes/old.md)\n- [ ] which one\n\n'
        f"**Conflict type**: principled\n**Description**: {SIDE} old\n**Compiled page**: {page}\n"
    )


MAIN_WORDS = ("LAMP disagrees", "LOG kept", "same person?")


def test_a_reader_of_one_location_lists_the_questions_about_its_pages(queue: Store) -> None:
    shown = queue.ask(MAIN_READER, "list_pending_questions")
    assert SIDE not in json.dumps(shown) and "side/" not in json.dumps(shown)
    assert [q["question"] for q in shown["items"]] == list(MAIN_WORDS)
    assert shown["total"] == 3


def test_a_reader_of_one_location_lists_the_merges_of_its_pages(queue: Store) -> None:
    shown = queue.ask(MAIN_READER, "list_pending_merges")
    shown = shown if isinstance(shown, list) else [shown]
    assert [m["merge_target_name"] for m in shown] == ["boat-page"]


def test_the_decision_queue_and_its_counts_are_of_the_items_shown(queue: Store) -> None:
    shown = queue.ask(MAIN_READER, "list_pending_decisions")
    assert SIDE not in json.dumps(shown)
    kinds = sorted(item["type"] for item in shown["items"])
    assert kinds == ["audit", "merge", "question", "question", "question"]
    assert (shown["total"], shown["pending"], shown["held"], shown["hidden_total"]) == (5, 5, 0, 0)

    first = queue.ask(MAIN_READER, "list_pending_decisions", limit=2)
    assert (first["total"], first["next_offset"]) == (5, 2)

    digest = queue.ask(MAIN_READER, "queue_digest")
    assert SIDE not in json.dumps(digest)
    assert digest["pending_total"] == 5
    assert digest["by_type"] == {"audit": 1, "merge": 1, "question": 3}
    assert digest["backlog"] == {} and digest["budget"]["answered_today"] == 0


def test_the_other_tools_over_queue_records_follow_the_same_rule(queue: Store) -> None:
    axioms = queue.ask(MAIN_READER, "list_axiom_audit")
    axioms = axioms if isinstance(axioms, list) else [axioms]
    assert [a["slug"] for a in axioms] == [queue.main_page.stem]

    config = {**queue.config, "librarian": {"reasoning_tier_auditing_enabled": True}}
    (queue.knowledge / "athenaeum.yaml").write_text(yaml.safe_dump(config))
    sampled = {
        sub: queue.ask(sub, "calibration_summary")["T1"]["sampled"] for sub in (MAIN_READER, OWNER)
    }
    assert sampled == {MAIN_READER: 1, OWNER: 2}
    assert queue.ask(MAIN_READER, "scan_retraction_cascade") == {"flagged": 0, "items": []}


def test_the_owner_lists_every_item(queue: Store) -> None:
    for _ in range(2):  # also after a caller who is shown a part of it
        shown = queue.ask(OWNER, "list_pending_decisions")
        assert shown["total"] == 13
        assert queue.ask(OWNER, "list_pending_questions")["total"] == 9
        assert queue.ask(OWNER, "queue_digest")["pending_total"] == 13
        assert len(queue.ask(OWNER, "list_axiom_audit")) == 2
        queue.call(MAIN_READER, "list_pending_decisions")
        queue.call(MAIN_READER, "queue_digest")


def test_an_id_of_every_sort_shown_over_the_network_is_found_again(queue: Store) -> None:
    from athenaeum.decision_ids import stored_id
    from athenaeum.page_recompile_plan import PAGE_RECOMPILE_LEDGER_FILENAME
    from athenaeum.queue_ids import make_key

    with acting_as(access.context.cli()):
        make_key(queue.store, queue.config)
        rows = {
            "_pending_retractions.jsonl": {"merge_id": "0a" * 6, "retracted_ref": "n/a.md"},
            "_quarantine.jsonl": {"kind": "quarantine", "ref": "n/b.md", "bound": "size"},
            "_rule_proposals.jsonl": {"kind": "proposal", "source": "feed"},
            "_dimension_proposals.jsonl": {"kind": "proposal", "name": "season"},
            "_auto_apply_proposals.jsonl": {"kind": "proposal", "action": "merge"},
            "_policy_pack_edit_proposals.jsonl": {"kind": "proposal", "pack_name": "p"},
            "_schema_amendment_proposals.jsonl": {"kind": "proposal", "page_type": "person"},
            "_relevance_policy_edit_proposals.jsonl": {"kind": "proposal", "rule": {}},
            PAGE_RECOMPILE_LEDGER_FILENAME: {"kind": "queued", "uid": "aaaa0001"},
        }
        for number, (name, row) in enumerate(rows.items()):
            row = {"id": f"{number:016x}", "created_at": "2024-04-10T00:00:00Z", **row}
            (queue.wiki / name).write_text(json.dumps(row) + "\n", encoding="utf-8")
        here = {i["id"]: i["type"] for i in list_pending_decisions(queue.store)}
    shown = queue.ask(OWNER, "list_pending_decisions")["items"]
    with acting_as(access.context.cli()):
        found = {stored_id(queue.store, queue.config, i["id"]): i["type"] for i in shown}
    assert found == here and len(set(here.values())) > 10
    assert not set(here) & {i["id"] for i in shown}


def test_a_listing_for_one_reader_leaves_the_stored_queue_as_it_was(
    tmp_path: Path, issuer: _FakeIssuer
) -> None:
    """Also when that reader may write the main location."""
    world = Store(tmp_path, issuer, _raise_items, main_rights=("read", "write", "compile"))
    # A listing over the network writes nothing, so the owner lists once on this machine.
    with acting_as(access.context.cli()):
        list_pending_decisions(world.store)
    names = ("_pending_decisions.jsonl", "_decision_presentations.jsonl")
    stored = {p.name: p.read_bytes() for p in world.wiki.glob("_*") if p.is_file()}
    assert any(name in stored for name in names), sorted(stored)
    for tool in ("list_pending_decisions", "queue_digest", "list_pending_questions"):
        assert SIDE not in json.dumps(world.ask(MAIN_READER, tool))
    assert {p.name: p.read_bytes() for p in world.wiki.glob("_*") if p.is_file()} == stored


def test_a_question_says_which_location_its_pages_are_in(queue: Store) -> None:
    from athenaeum.answers import parse_pending_questions

    asked = parse_pending_questions(queue.wiki / "_pending_questions.md")
    stamped = {pq.source: pq.page_locations for pq in asked if pq.page_locations}
    assert stamped == {
        "notes/Jane Doe.md": (MAIN,),
        "notes/Heron Diary.md": ("side",),
        "notes/c.md": (MAIN,),
        "notes/d.md": ("side",),
    }
    assert all("Page location" not in pq.description + str(pq.answer_lines) for pq in asked)


def test_a_store_with_one_location_stamps_no_question(tmp_path: Path) -> None:
    from athenaeum.models import EscalationItem
    from athenaeum.tiers import tier4_escalate

    knowledge = make_knowledge(tmp_path, None)
    item = EscalationItem("n/a.md", "A", "principled", "b", compiled_page="open-widget.md")
    path = knowledge / "wiki" / "_pending_questions.md"
    with acting_as(access.context.cli()):
        tier4_escalate([item], path, store=storage.facade_for(knowledge, {}))
    assert "**Compiled page**: open-widget.md" in path.read_text()
    assert "Page location" not in path.read_text()


def test_a_page_reached_through_a_link_is_in_both_locations(tmp_path: Path) -> None:
    knowledge = make_knowledge(tmp_path, None)
    page = _page(knowledge / "side", "bbbb0001", "Heron Diary", SIDE, "journal")
    link = knowledge / "wiki" / "linked.md"
    link.symlink_to(page)
    with acting_as(access.context.cli()):
        store = storage.facade_for(knowledge, _config())
        assert storage.locations_of_path(store, page) == {"side"}
        assert storage.locations_of_path(store, link) == {MAIN, "side"}
        assert storage.locations_of_path(store, tmp_path / "elsewhere.md") == frozenset()
        assert storage.page_locations(store) == (MAIN, "side")


# -- a caller who may only read ---------------------------------------------------------


def test_a_reader_lists_the_queue_of_a_store_with_one_location(
    tmp_path: Path, issuer: _FakeIssuer
) -> None:
    world = World(tmp_path, issuer)
    question = world.knowledge / "wiki" / "_pending_questions.md"
    question.write_text(
        '# Pending Questions\n\n## [2026-01-02] Entity: "Lamp" (from notes/a.md)\n'
        "- [ ] which lamp\n\n**Description**: two of them\n"
    )
    before = sorted(p.name for p in question.parent.iterdir())
    for tool, key in (("list_pending_decisions", "total"), ("queue_digest", "pending_total")):
        failed, text = world.call(MAIN_READER, tool)
        assert not failed, text
        assert json.loads(text)[key] == 1
    assert sorted(p.name for p in question.parent.iterdir()) == before


# -- search and lookup ---------------------------------------------------------------


def _many(world: Store) -> None:
    """More side pages with the word "lantern" than one search fetches, and six main ones."""
    for n in range(45):
        _page(world.side, f"cccc{n:04d}", f"Entry {n}", "lantern lantern lantern", "journal")
    for n in range(6):
        word = "lantern" if n == 1 else "candle"
        body = f"Works on the lighthouse with many other colleagues and once held a {word}."
        _page(world.wiki, f"dddd{n:04d}", f"Person {n}", body, "person")


def _none(world: Store) -> None:
    _many(world)
    for path in world.side.glob("cccc*"):
        path.unlink()


def _hits(answer: str) -> list[str]:
    """The pages named, without their scores."""
    lines = [line for line in answer.splitlines() if line.startswith(("### ", "memory has"))]
    return [line.split(" (score")[0] for line in lines]


@pytest.mark.parametrize("backend", ["fts5", "vector", "keyword"])
def test_a_search_is_answered_from_the_pages_the_caller_may_read(
    tmp_path: Path, issuer: _FakeIssuer, backend: str
) -> None:
    if backend == "vector":
        pytest.importorskip("chromadb")
    both = Store(tmp_path / "both", issuer, _many, backend=backend)
    alone = Store(tmp_path / "alone", issuer, _none, backend=backend)
    queries = ("lantern", "lighthouse", "lighthouse lantern", "Person 1", "Entry 3", "nothing")
    for query in queries:
        got = both.ask(MAIN_READER, "recall", query=query, top_k=3)
        want = alone.ask(MAIN_READER, "recall", query=query, top_k=3)
        assert "cccc" not in got and not any("Entry" in hit for hit in _hits(got))
        if backend == "vector":
            # Distances to the same pages; how many are close enough does not differ.
            assert sorted(_hits(got)) == sorted(_hits(want)), query
        else:
            assert len(_hits(got)) == len(_hits(want)), query
            assert got.partition("memory has")[2] == want.partition("memory has")[2], query
    assert "Person 1" in both.ask(MAIN_READER, "recall", query="lantern")
    if backend != "keyword":  # which reads the wiki folder only
        assert "Entry" in both.ask(OWNER, "recall", query="lantern")


def test_a_reader_of_the_second_location_reads_its_pages_by_uid(
    tmp_path: Path, issuer: _FakeIssuer
) -> None:
    world = Store(tmp_path, issuer)
    # A search is of the main location, and is refused to who may not read it.
    assert world.call(SIDE_READER, "recall", query="lamp") == (True, "athenaeum: not-permitted")
    read = world.ask(SIDE_READER, "read_entity", uid="bbbb0001", entity_class="journal")
    assert SIDE in json.dumps(read)
    assert world.ask(SIDE_READER, "read_entity", uid="aaaa0001", entity_class="person") == {
        "ok": False,
        "error": "entity not found: uid='aaaa0001'",
    }


@pytest.mark.parametrize("owner_first", [False, True])
def test_a_page_is_read_by_uid_whatever_other_locations_there_are(
    tmp_path: Path, issuer: _FakeIssuer, owner_first: bool
) -> None:
    world = Store(tmp_path, issuer)

    def read(sub: str, uid: str) -> Any:
        return world.ask(sub, "read_entity", uid=uid, entity_class="person")

    if owner_first:
        assert SIDE in json.dumps(read(OWNER, "bbbb0001"))
    assert "Keeps the lamp." in read(MAIN_READER, "aaaa0001")["body"]
    unknown = read(MAIN_READER, "ffff9999")
    assert read(MAIN_READER, "bbbb0001") == {
        **unknown,
        "error": unknown["error"].replace("ffff9999", "bbbb0001"),
    }
    assert SIDE in json.dumps(read(OWNER, "bbbb0001"))
    # A uid on two pages is one page to whoever may read one of them.
    _page(world.wiki, "eeee0001", "Twice Here", "The main one.", "person")
    _page(world.side, "eeee0001", "Twice There", f"{SIDE} one.", "journal")
    assert "The main one." in read(MAIN_READER, "eeee0001")["body"]
    assert "more than one" in read(OWNER, "eeee0001")["error"]


def test_classes_and_listings_are_of_the_pages_the_caller_may_read(
    tmp_path: Path, issuer: _FakeIssuer
) -> None:
    world = Store(tmp_path, issuer, _many)
    counts = {c["name"]: c["count"] for c in world.ask(OWNER, "entity_schema")["classes"]}
    assert counts["person"] == 7
    # The classes are the main location's: they are not told to who may not read it.
    assert world.call(SIDE_READER, "entity_schema") == (True, "athenaeum: not-permitted")
    listed = world.ask(MAIN_READER, "enumerate_entities", entity_type="person")
    assert len(listed["hits"]) == 7
    assert world.ask(MAIN_READER, "enumerate_entities", entity_type="journal")["hits"] == []
    # The index every caller shares still holds every page.
    assert "Entry" in world.ask(OWNER, "recall", query="lantern")
    after = {c["name"]: c["count"] for c in world.ask(OWNER, "entity_schema")["classes"]}
    assert after == counts


def test_a_location_the_policy_does_not_name_holds_nothing_back_from_the_owner(
    tmp_path: Path, issuer: _FakeIssuer
) -> None:
    """Nobody can be granted it, so it is no reason to show the owner less."""

    def vaulted(world: Store) -> None:
        world.config["storage"]["adapters"]["shut"] = {
            "backing_store": "markdown",
            "surface_root": "shut",
            "sensitive": True,
            "corpus_policy": {"embedded": False, "recallable": False},
        }
        world.config["storage"]["routes"] = [{"page_type": "medical", "to": ["shut"]}]
        page = _page(world.knowledge / "shut", "eeee0009", "Heron Case", SIDE, "medical")
        path = world.wiki / "_pending_questions.md"
        path.write_text("# Pending Questions\n\n" + _question_about(page))

    world = Store(tmp_path, issuer, vaulted)
    assert world.ask(OWNER, "list_pending_questions")["total"] == 1
    assert world.ask(OWNER, "list_pending_decisions")["total"] == 1
    assert world.ask(MAIN_READER, "list_pending_questions")["items"] == []
    assert world.ask(MAIN_READER, "queue_digest")["pending_total"] == 0


def test_an_item_kind_that_names_no_page_is_for_who_may_read_every_page(queue: Store) -> None:
    from athenaeum.queue_access import QueueReader

    with acting_as(access.context.cli()), access.authorizing():
        store = storage.facade_for(queue.knowledge, queue.config)
        full = QueueReader(store)
        part = QueueReader(store)
        part.may_read = lambda name: name == MAIN  # type: ignore[method-assign]
        assert full.reads_everything and not part.reads_everything
        raw = {"original_path": "notes/a.md"}
        shown = {
            kind: (full.shows(item), part.shows(item))
            for kind, item in {
                "retraction": {"type": "retraction", "id": "r", "payload": {}},
                "rule": {"type": "proposed-rule", "id": "p", "payload": {}},
                "unheard of": {"type": "new", "id": "n"},
                "gone question": {"type": "question", "id": "none"},
                "raw note": {"type": "quarantine", "id": "q", "payload": raw},
                "main page": {"type": "page-recompile", "id": "c", "payload": {"uid": "aaaa0001"}},
                "side page": {"type": "page-recompile", "id": "c", "payload": {"uid": "bbbb0001"}},
            }.items()
        }
        for key, named in {
            "a ruling": {"never_merge_rulings": [{"target_uid": "bbbb0001"}]},
            "a ruling with no uid": {"never_merge_rulings": [{"target_name": "Heron"}]},
            "an action": {"page_actions": ["attach:bbbb0001"]},
            "a move": {"groups": [{"key": "bbbb0001", "name": "bbbb0001"}]},
            "main ones only": {
                "never_merge_rulings": [{"target_uid": "aaaa0002"}],
                "page_actions": ["move-alias:aaaa0002:x"],
                "groups": [{"key": "early", "name": "Early years"}],
            },
        }.items():
            plan = {"uid": "aaaa0001", "outline": named}
            shown[key] = (True, part.shows({"type": "page-recompile", "payload": plan}))
    assert shown == {
        "a ruling": (True, False),
        "a ruling with no uid": (True, False),
        "an action": (True, False),
        "a move": (True, False),
        "main ones only": (True, True),
        "retraction": (True, False),
        "rule": (True, False),
        "unheard of": (True, False),
        "gone question": (True, False),
        "raw note": (True, True),
        "main page": (True, True),
        "side page": (True, False),
    }
