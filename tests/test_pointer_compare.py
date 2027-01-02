# SPDX-License-Identifier: Apache-2.0
"""A caller who may not read a withheld value cannot tell which pointers are equal (athenaeum#4510).

Every person, organisation and address here is invented.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.mcp_server import create_server
from athenaeum.remote_policy import build_remote_policy
from athenaeum.storage.loading import load_config
from athenaeum.storage.markers import pointer_text
from tests import test_vault_read_grant as grant
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    UNMAPPED,
    Model,
    compile_store,
    note,
    opened,
    page,
    seed,
)

# The fixtures of a network server whose caller the test chooses.
_no_ambient_serve_auth_env = grant._no_ambient_serve_auth_env
_fresh_rights = grant._fresh_rights
issuer = grant.issuer
knowledge = grant.knowledge

WRONG_EMAIL = "ada.quill@work.example.com"
STREET, WRONG_STREET = "48 Maple Street, Springfield", "1200 Birch Lane, Springfield"
#: What a person's page holds, and the right and a wrong guess at it.
GUESSES = {"email": (PRIVATE_EMAIL, WRONG_EMAIL), "street": (STREET, WRONG_STREET)}
POINTER = re.compile(r"\[sensitive:[\w-]+:([0-9a-f]{32})")
#: What differs between two runs of one store whatever its values are.
RUN = re.compile(
    r"\d{8}T\d{6}Z?-[0-9a-f]{8}|\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|\+00:00)?"
)
ID_ONE, ID_TWO = "0123456789abcdef" * 2, "fedcba9876543210" * 2


def serve(root: Path, *, sensitive_reads: bool | None = False, backend: str = "keyword") -> Any:
    """The server over *root*; ``None`` is a local one, which has no remote policy."""
    config = load_config(root)
    remote: dict[str, Any] = {}
    if sensitive_reads is not None:
        policy = build_remote_policy(profile="remote", sensitive_reads=sensitive_reads)
        remote = {"transport": "http", "remote_policy": policy}
    return create_server(
        storage.facade_for(root, config),
        cache_dir=root.parent / "cache",
        config=config,
        search_backend=backend,
        **remote,
    )


def ask(server: Any, tool: str, **arguments: Any) -> str:
    """The whole reply, as text."""
    result = asyncio.run(server.call_tool(tool, arguments))
    blocks = [getattr(block, "text", "") for block in result.content]
    return "\n".join([json.dumps(result.structured_content, ensure_ascii=False), *blocks])


def shown(reply: str) -> str:
    """*reply* with a dash that JSON escaped, once or twice, written as itself."""
    return re.sub(r"\\+u2014", "—", reply)


#: The calls made to each read tool; one that is not named takes no argument.
CALLS: dict[str, list[dict[str, Any]]] = {
    "recall": [
        {"query": "Ada Quill"},
        {"query": "Larkspur Press"},
        {"query": "reached value withheld"},
        {"query": "sensitive contact-details", "history": True},
        {"query": PRIVATE_EMAIL},
        {"query": "quill reached", "include_sensitive": True},
        *({"query": f"{digit}{digit} 0{digit}"} for digit in "0123456789abcdef"),
    ],
    "read_entity": [
        {"uid": uid, "entity_class": cls, "include_sensitive": flag}
        for uid, cls in ((PERSON_UID, "person"), (COMPANY_UID, "company"))
        for flag in (False, True)
    ],
    "enumerate_entities": [
        {"entity_type": cls, "fields": ["description", "aliases"], "sort_key": "description"}
        for cls in ("person", "company")
    ],
}


def replies(server: Any) -> dict[str, str]:
    """What every read tool the server lists answers."""
    found = {}
    for tool in asyncio.run(server.list_tools()):
        if tool.annotations is None or not tool.annotations.readOnlyHint:
            continue
        for number, arguments in enumerate(CALLS.get(tool.name, [{}])):
            found[f"{tool.name} {number}"] = RUN.sub("<run>", ask(server, tool.name, **arguments))
    return found


def guessed(
    tmp_path: Path, config: dict[str, Any], held: str, guess: str, backend: str
) -> dict[str, str]:
    """A person's page holds *held*; a remote caller notes *guess* about a company."""
    root = seed(tmp_path / "home" / "store", config)
    model = Model(
        {value: "match" for values in GUESSES.values() for value in values},
        merge={
            "# Ada Quill": f"Ada can be reached at {held}.",
            "# Larkspur Press": f"Larkspur Press can be reached at {guess}.",
        },
    )
    with pytest.MonkeyPatch.context() as patch:
        # The second store is at the path of the first. With one cache for both, its empty private
        # location would count as the first one's with its disk away (athenaeum#4580).
        patch.setenv("ATHENAEUM_CACHE_DIR", str(root.parent / "machine"))
        note(root, 0, f"Ada Quill can be reached at {held}.\n")
        assert compile_store(root, model, patch) == 0
        ask(serve(root), "remember", content=f"Larkspur Press can be reached at {guess}.")
        assert compile_store(root, model, patch) == 0
    written = [
        set(POINTER.findall((root / "wiki" / name).read_text(encoding="utf-8")))
        for name in (PERSON_PAGE, COMPANY_PAGE)
    ]
    assert all(written) and (written[0] == written[1]) is (guess == held)
    if backend == "fts5":
        from athenaeum.search import get_backend

        with opened(root) as store:
            get_backend("fts5").build_index(store, root.parent / "cache", config=load_config(root))
    found = replies(serve(root, backend=backend))
    (tmp_path / "home").rename(tmp_path / f"done-{guess.partition('@')[2] or guess[:4]}")
    return found


@pytest.mark.parametrize("backend", ["keyword", "fts5"])
@pytest.mark.parametrize("config", [MAPPED, UNMAPPED], ids=["mapped", "unmapped"])
@pytest.mark.parametrize("held, wrong_guess", GUESSES.values(), ids=GUESSES)
def test_a_right_and_a_wrong_guess_get_the_same_replies(
    tmp_path: Path, config: dict[str, Any], backend: str, held: str, wrong_guess: str
) -> None:
    right = guessed(tmp_path, config, held, held, backend)
    wrong = guessed(tmp_path, config, held, wrong_guess, backend)

    assert {"recall 0", "read_entity 0", "enumerate_entities 0"} <= set(right)
    assert "[sensitive:contact-details — value withheld]" in shown(right["read_entity 0"])
    assert "[sensitive:contact-details — value withheld]" in shown(right["recall 0"])
    assert right == wrong
    assert not any(held in v for k, v in right.items() if k.startswith("read_entity"))
    assert not POINTER.search("".join([*right.values(), *wrong.values()]))


def pointer(record_id: str, rule: str = "contact-details") -> str:
    return pointer_text(rule, record_id)


def two_pointers(tmp_path: Path, person: str, company: str) -> Path:
    """A store whose two pages hold a pointer in every place a reply is made from."""

    def filled(uid: str, kind: str, name: str, other: str, record: str) -> str:
        mark = pointer(record)
        # A long line of frontmatter is folded, here right after the record id.
        folded = mark.replace(f"{record} ", f"{record}\n  ")
        return (
            f"---\nuid: {uid}\ntype: {kind}\nname: {name}\ndescription: >-\n  {folded}\n"
            f"tags:\n- '{mark}'\naliases:\n- '{mark}'\n---\n\n# {name}\n\n"
            f"{'Early words. ' * 28}{mark} See [[{other}]].\n"
        )

    marked = f"'Reach {pointer(person)}'"
    pages = {
        PERSON_PAGE: filled(PERSON_UID, "person", "Ada Quill", "aaaa0003", person),
        COMPANY_PAGE: filled(COMPANY_UID, "company", "Larkspur Press", PERSON_UID, company),
        "aaaa0003-reach.md": page("aaaa0003", "person", marked, "Words about nothing."),
    }
    return seed(tmp_path / "home" / "store", UNMAPPED, pages=pages)


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted((root / "wiki").rglob("*.md"))
    }


@pytest.mark.parametrize("backend", ["keyword", "fts5"])
def test_no_reply_depends_on_which_pointer_a_page_holds(tmp_path: Path, backend: str) -> None:
    from athenaeum.search import get_backend

    found = []
    for company in (ID_ONE, ID_TWO):
        root = two_pointers(tmp_path, ID_ONE, company)
        cache = root.parent / "cache"
        with opened(root) as store:
            get_backend("fts5").build_index(store, cache, config=load_config(root))
        before = snapshot(root)
        found.append(replies(serve(root, backend=backend)))
        assert snapshot(root) == before
        (tmp_path / "home").rename(tmp_path / f"done-{company}")

    assert found[0] == found[1]
    whole = "".join(found[0].values())
    assert ID_ONE not in whole and ID_TWO not in whole
    assert "Reach [sensitive:contact-details" in found[0]["recall 0"]  # the name of a link


def test_a_listing_neither_matches_nor_encodes_a_record_id(tmp_path: Path) -> None:
    import base64

    server = serve(two_pointers(tmp_path, ID_ONE, ID_TWO))

    def listing(**arguments: Any) -> dict[str, Any]:
        reply = asyncio.run(server.call_tool("enumerate_entities", arguments))
        return dict(reply.structured_content)

    for kind in ("substring", "regex"):
        predicate = {"fields": "description", "kind": kind, "value": ID_ONE[:6]}
        assert listing(entity_type="person", predicates=[predicate])["hits"] == []
    marked = {"fields": "description", "kind": "substring", "value": "value withheld"}
    assert len(listing(entity_type="person", predicates=[marked])["hits"]) == 1
    cut = listing(entity_type="person", sort_key="description", limit=1)
    assert ID_ONE not in base64.urlsafe_b64decode(cut["next_cursor"]).decode()
    rest = listing(
        entity_type="person", sort_key="description", limit=1, cursor=cut["next_cursor"]
    )
    assert {h["uid"] for h in [*cut["hits"], *rest["hits"]]} == {PERSON_UID, "aaaa0003"}


#: A record id as the screen makes one, and one that no page holds.
HELD_ID, NO_ID = "3fa9c1d27b4e8a065d1c9f2e7a3bac4e", "7b2e4a915cdf3086ea4b17c9d5f2ae81"
ACCENTS = str.maketrans("abcdef0123456789", "áƀćďéḟ\u0660123456789")


def spellings(record: str) -> list[str]:
    """Words the search engines take for *record*, or for a part of it."""
    accented = [
        record[:at] + record[at].translate(ACCENTS) + record[at + 1 :]
        for letter in "ace"
        for at in [record.find(letter)]
        if at >= 0
    ]
    return [
        record,
        record.upper(),
        *accented,
        *(record + end for end in ("s", "es", "ed", "ing", "ly", "'s")),
        record[:-1],
        record[:-2],
        record[1:],
        record[2:],
        record[:8],
        record[:8] + "*",
        f'"{record}"',
        f"{record[:16]} {record[16:]}",
        f"{record[:16]}-{record[16:]}",
        f"{record[:8]}_{record[8:]}",
        f"contact-details:{record}",
        f"contact-details {record} quill",
        pointer(record),
    ]


def indexed(root: Path) -> None:
    from athenaeum.search import get_backend

    with opened(root) as store:
        get_backend("fts5").build_index(store, root.parent / "cache", config=load_config(root))


@pytest.mark.parametrize("sensitive_reads", [False, None], ids=["remote", "owner"])
@pytest.mark.parametrize("backend", ["keyword", "fts5"])
def test_no_spelling_of_a_record_id_finds_a_page(
    tmp_path: Path, backend: str, sensitive_reads: bool | None
) -> None:
    """The owner too: an engine holds the fixed text, whoever asks."""
    root = two_pointers(tmp_path, HELD_ID, HELD_ID)
    indexed(root)
    server = serve(root, sensitive_reads=sensitive_reads, backend=backend)

    def said(query: str) -> str:
        reply = ask(server, "recall", query=query)
        for echo in (repr(query), json.dumps(repr(query))[1:-1]):
            reply = reply.replace(echo, "<query>")
        if sensitive_reads is None:
            # The owner is shown the pages, and the passage is picked from what they are
            # shown: compare which pages were found, and their scores.
            return str(re.findall(r"### \d+\. .*?\(score: [^)]*\)", reply))
        return reply

    def read(word: str) -> str:
        """``read_entity`` asked for *word* as a uid, without the echo of it."""
        reply = ask(server, "read_entity", uid=word, entity_class="person")
        once = [json.dumps(word, ensure_ascii=flag)[1:-1] for flag in (False, True)]
        twice = [json.dumps(w, ensure_ascii=False)[1:-1] for w in once]
        for echo in sorted({word, repr(word), *once, *twice}, key=len, reverse=True):
            reply = reply.replace(echo, "<uid>")
        return reply

    for held, never in zip(spellings(HELD_ID), spellings(NO_ID), strict=True):
        assert said(held) == said(never), held
    assert "Larkspur Press" in said("Words about")  # the pages are there to be found

    for held, never in zip(spellings(HELD_ID), spellings(NO_ID), strict=True):
        if sensitive_reads is False:
            assert read(held) == read(never), held
        for kind in ("substring", "regex"):
            replies_to = [
                ask(
                    server,
                    "enumerate_entities",
                    entity_type="person",
                    predicates=[{"fields": "description", "kind": kind, "value": value}],
                )
                for value in (held, never)
            ]
            if sensitive_reads is False:
                assert replies_to[0] == replies_to[1], (kind, held)


def as_before_the_upgrade(root: Path) -> None:
    """The index of *root* as the last version left it: pointers and all, plain hashes."""
    cache, wiki = root.parent / "cache", root / "wiki"
    manifest = cache / "fts5-manifest.json"
    found = json.loads(manifest.read_text(encoding="utf-8"))
    found["version"] = 4
    found["hashes"] = {
        name: hashlib.sha256((wiki / name).read_bytes()).hexdigest() for name in found["hashes"]
    }
    manifest.write_text(json.dumps(found), encoding="utf-8")
    with contextlib.closing(sqlite3.connect(cache / "wiki-index.db")) as conn, conn:
        for name in found["hashes"]:
            text = (wiki / name).read_text(encoding="utf-8")
            if "[sensitive:" in text:
                conn.execute("UPDATE wiki SET body = ? WHERE filename = ?", (text, name))


def rows(root: Path) -> dict[str, tuple[int, str]]:
    with contextlib.closing(sqlite3.connect(root.parent / "cache" / "wiki-index.db")) as conn:
        found = conn.execute("SELECT filename, rowid, * FROM wiki").fetchall()
    return {row[0]: (row[1], " ".join(map(str, row[2:]))) for row in found}


@pytest.mark.parametrize("first", ["listing", "one file"])
def test_the_first_build_after_an_upgrade_redoes_only_the_pages_with_a_pointer(
    tmp_path: Path, first: str
) -> None:
    from athenaeum.search import get_backend, reindex_would_change

    root = two_pointers(tmp_path, HELD_ID, HELD_ID)
    plain = root / "wiki" / "bbbb0001-plain.md"
    plain.write_text(page("bbbb0001", "person", "Plain", "Nothing withheld."), encoding="utf-8")
    indexed(root)
    assert HELD_ID not in str(rows(root))
    as_before_the_upgrade(root)
    before, cache = rows(root), root.parent / "cache"
    assert HELD_ID in str(before)

    with opened(root) as store:
        config = load_config(root)
        assert reindex_would_change(store, cache_dir=cache, config=config, backend="fts5")
        if first == "one file":  # what `remember` does, before anything lists the pages
            written = root / "wiki" / "cccc0001-new.md"
            written.write_text(page("cccc0001", "person", "New", "Newer."), encoding="utf-8")
            get_backend("fts5").build_index(store, cache, config=config, only_files=[written])
    indexed(root)

    after = rows(root)
    assert HELD_ID not in str(after)
    assert after[plain.name] == before[plain.name]  # not written again


def test_an_upgrade_rewrites_nothing_in_a_store_without_pointers(tmp_path: Path) -> None:
    root = seed(tmp_path / "home" / "store", UNMAPPED)
    indexed(root)
    as_before_the_upgrade(root)
    before = rows(root)
    assert before
    indexed(root)
    assert rows(root) == before


def test_the_owner_on_this_machine_still_sees_each_pointer(tmp_path: Path) -> None:
    from athenaeum.context import build_context
    from athenaeum.recall_service import entity_read, recall_search
    from athenaeum.search import get_backend

    root = two_pointers(tmp_path, ID_ONE, ID_TWO)
    server = serve(root, sensitive_reads=None)
    read = ask(server, "read_entity", uid=PERSON_UID, entity_class="person")
    assert pointer(ID_ONE) in shown(read)
    assert pointer(ID_TWO) in shown(ask(server, "recall", query="Larkspur Press"))
    listed = ask(server, "enumerate_entities", entity_type="person", fields=["description"])
    assert pointer(ID_ONE) in shown(listed)

    # What the command line and the hooks call.
    config, cache = load_config(root), root.parent / "cache"
    with opened(root) as store:
        get_backend("fts5").build_index(store, cache, config=config)
        assert ID_ONE in recall_search(store, "Ada Quill", config=config)
        assert ID_ONE in entity_read(store, PERSON_UID, page_class="person", config=config)
        turn = build_context(
            "Ada Quill", "s1", cache_dir=cache, use_llm=False, config=config, store=store
        )
        # What a turn is told comes from the index, which holds the fixed text.
        marker = "[sensitive:contact-details — value withheld]"
        assert ID_ONE not in str(turn) and marker in str(turn)


def reading(
    served: Any, principal: Any, uid: str, entity_class: str = "person"
) -> tuple[str, str]:
    """What *principal* gets for a page over the network, without and with sensitive values."""
    arguments = {"uid": uid, "entity_class": entity_class}
    plain = served.call(principal, "read_entity", **arguments)
    return shown(plain), shown(
        served.call(principal, "read_entity", **arguments, include_sensitive=True)
    )


def test_a_remote_caller_sees_the_pointers_of_a_place_they_may_read(
    knowledge: Path, issuer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = copy.deepcopy(grant.CONFIG)
    del config["storage"]["routes"][1]  # else a contact value can also be in the other vault
    monkeypatch.setattr(grant, "CONFIG", config)
    page_path = knowledge / "wiki" / "alex.md"
    unknown = pointer(ID_TWO, "no-such-rule")
    page_path.write_text(
        page_path.read_text(encoding="utf-8") + f"\nReach {pointer(ID_ONE)}, {unknown}.\n",
        encoding="utf-8",
    )
    served = grant._Served(knowledge, issuer, monkeypatch)

    def answers(principal: Any) -> str:
        found = shown(served.call(principal, "recall", query="shared widgets"))
        return "".join([*reading(served, principal, "alex"), found])

    assert answers(grant.ALICE).count(pointer(ID_ONE)) == 3
    for other in (grant.BOB, grant.NOBODY, None):
        reply = answers(other)
        assert ID_ONE not in reply and ID_TWO not in reply
        assert reply.count("[sensitive:contact-details — value withheld]") == 3


def test_a_long_list_of_pointers_is_one_question_to_the_store(
    knowledge: Path, issuer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The access audit gets a row for each call, rule and place, not one for each page."""
    for number in range(200):
        uid = f"ab{number:06x}"
        text = page(uid, "person", f"'Person {number} {pointer(f'{number:032x}')}'", "Of note.")
        (knowledge / "wiki" / f"{uid}-person.md").write_text(text, encoding="utf-8")
    served = grant._Served(knowledge, issuer, monkeypatch)

    def places_asked(tool: str, count: int, **arguments: Any) -> list[str]:
        before = len(served.records())
        reply = shown(served.call(grant.BOB, tool, **arguments))
        assert reply.count("[sensitive:contact-details — value withheld]") >= count
        return [row["location"] for row in served.records()[before:]]

    listing = {"entity_type": "person", "limit": 200}
    assert places_asked("enumerate_entities", 200, **listing) == ["vault_a"]
    assert places_asked("recall", 20, query="person", top_k=20) == ["vault_a"]


def test_a_pointer_to_a_value_in_a_second_place_needs_both(
    tmp_path: Path, issuer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is in one vault, and the value on the contact record in the other."""
    config = copy.deepcopy(grant.CONFIG)
    config["storage"]["history"] = "none"
    config["storage"]["routes"][0]["to"] = ["vault_b"]
    config["storage"]["routes"][1]["to"] = ["vault_a"]
    root = seed(tmp_path / "store", config)
    note(root, 0, "Ada Quill gave an address.\n")
    model = Model({PRIVATE_EMAIL: "match"}, merge={"# Ada Quill": f"Reach {PRIVATE_EMAIL}."})
    with pytest.MonkeyPatch.context() as patch:
        assert compile_store(root, model, patch) == 0
    (record,) = POINTER.findall((root / "wiki" / PERSON_PAGE).read_text(encoding="utf-8"))
    company = root / "wiki" / COMPANY_PAGE  # a page with no contact record of its own
    company.write_text(company.read_text(encoding="utf-8") + f"\nAsk {pointer(record)}.\n")
    for vault, reader in (("vault_a", grant.ALICE), ("vault_b", grant.BOB)):
        (root / vault / "_store").mkdir(parents=True, exist_ok=True)
        (root / vault / "_store" / "access.yaml").write_text(grant._declaration(reader))
    assert list((root / "vault_a").rglob(f"{record}.md"))
    monkeypatch.setattr(grant, "CONFIG", load_config(root))
    served = grant._Served(root, issuer, monkeypatch)

    for reader in (grant.ALICE, grant.BOB):
        for reply in reading(served, reader, COMPANY_UID, "company"):
            assert "value withheld]" in reply
            assert record not in reply and PRIVATE_EMAIL not in json.loads(reply)["body"]


def test_the_review_lists_are_made_from_what_the_caller_sees(tmp_path: Path) -> None:
    from athenaeum.decision_answers import current_fingerprints
    from athenaeum.queue_ids import make_key
    from athenaeum.tiers import EscalationItem, tier4_escalate

    found: list[Any] = []
    for record in (ID_ONE, ID_TWO):
        root = two_pointers(tmp_path, ID_ONE, record)
        wiki, config = root / "wiki", load_config(root)
        note_says = f"The note says {'more ' * 20}{pointer(record)}, the page {pointer(ID_ONE)}."
        item = EscalationItem(
            raw_ref="sessions/a.md",
            entity_name="Larkspur Press",
            conflict_type="principled",
            description=note_says,
        )
        with opened(root) as store:
            tier4_escalate([item], wiki / "_pending_questions.md", config=config, store=store)
            make_key(store, config)
        (wiki / "_pending_merges.md").write_text(
            f'# Pending Merges\n\n## [2024-04-10] Merge: "Ada"\n- [ ]\n'
            f"**Sources**: wiki/{PERSON_PAGE}, wiki/{COMPANY_PAGE}\n\n"
            f"**Rationale**: both hold {pointer(record)}\n\n**Confidence**: 0.9\n\n"
            f"**Draft**:\n\n{'x ' * 985}{pointer(record)} end\n",
            encoding="utf-8",
        )
        server = serve(root)
        whole = "".join(replies(server).values())
        assert ID_ONE[:4] not in whole and ID_TWO[:4] not in whole
        merges = json.loads(ask(server, "list_pending_merges").splitlines()[0])["result"]
        listed = json.loads(ask(server, "list_pending_decisions").splitlines()[0])["items"]
        found.append([{**merge, "id": ""} for merge in merges])  # an id is keyed
        # An answer that names what either caller was shown is not stale.
        local = json.loads(
            ask(serve(root, sensitive_reads=None), "list_pending_decisions").splitlines()[0]
        )["items"]
        with opened(root) as store:
            for item in (*listed, *local):
                kind = "merge" if item["type"] == "merge" else "question"
                assert item["fingerprint"] in current_fingerprints(
                    store, kind, item["id"], config=config
                )
        (tmp_path / "home").rename(tmp_path / f"done-{record}")

    assert found[0] == found[1]


def test_the_view_of_a_text() -> None:
    marker = storage.pointer_view(lambda name: name == "open")(pointer(ID_ONE))
    view = storage.pointer_view(lambda name: name == "open")

    assert marker == "[sensitive:contact-details — value withheld]"
    assert view(pointer(ID_ONE, "open")) == pointer(ID_ONE, "open")
    whole = pointer(ID_ONE)
    for end in range(whole.index(ID_ONE) + 1, len(whole)):
        assert view(f"See {whole[:end]}… and [[more]]") == f"See {marker} and [[more]]"
    cut = json.dumps([whole[:60] + "…", ["kept]"]], ensure_ascii=False)
    assert json.loads(view(cut)) == [marker, ["kept]"]]
    both = view({pointer(ID_ONE): 1, pointer(ID_TWO): [pointer(ID_TWO), None, 2]})
    assert list(both.values()) == [1, [marker, None, 2]]
    assert "[sensitive:pii — value not stored (discarded)]" == view(
        "[sensitive:pii — value not stored (discarded)]"
    )
