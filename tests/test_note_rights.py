# SPDX-License-Identifier: Apache-2.0
"""A note from a caller who may not read contact details waits for the owner's answer.

Every person, organisation and address is invented.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, storage
from athenaeum.cli import main
from athenaeum.intake import discover_raw_files
from athenaeum.mcp_server import create_server
from athenaeum.models import parse_frontmatter
from athenaeum.note_rights import ALL_RIGHTS, rights_of
from athenaeum.remote_policy import build_remote_policy
from athenaeum.storage import content_reader_for
from athenaeum.storage.loading import load_config
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    Model,
    allow,
    compile_store,
    half_of,
    opened,
    page,
    seed,
    text_of,
)

OTHER_EMAIL = "someone.else@far.example.com"
THIRD_UID = "aaaa0004"
THIRD_PAGE = f"{THIRD_UID}-cal-rook.md"


def _serve(root: Path, *, remote: bool = True, sensitive_reads: bool = False) -> Any:
    config = load_config(root)
    options: dict[str, Any] = {}
    if remote:
        policy = build_remote_policy(profile="remote", sensitive_reads=sensitive_reads)
        options = {"transport": "http", "remote_policy": policy}
    with access.authorizing():
        store = storage.facade_for(root, config)
        return create_server(store, cache_dir=root.parent / "cache", config=config, **options)


def _ask(server: Any, tool: str, **arguments: Any) -> str:
    reply = asyncio.run(server.call_tool(tool, arguments))
    return json.dumps(reply.structured_content, ensure_ascii=False)



class _Reader(Model):
    """A model whose classifier finds *found* in the note that has *word* in it."""

    def __init__(self, found: list[dict[str, Any]], merge: dict[str, str], word: str) -> None:
        super().__init__({}, merge=merge)
        self.found, self.word = found, word

    def respond(self, params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        if "## Entity to create" in user:
            return "# Bo Lark\n\nLikes marmalade.\n"
        if "## Existing page content" not in user and "<flagged_values>" not in user:
            known = {"entity_type": "person", "tags": [], "access": "internal"}
            found = self.found if self.word in user else []
            said = {"observations": "Likes marmalade."}
            return json.dumps(
                [f | said if "candidate_uid" in f else known | said | f for f in found]
            )
        return super().respond(params)


def _note(body: str, **fields: str) -> str:
    head = "".join(f"{name}: {value}\n" for name, value in fields.items())
    return f"---\n{head}---\n{body}\n" if head else body


V = PRIVATE_EMAIL
MAIL = {"observed_at": "2024-04-10", "source": "user:mail"}
#: The note, what the classifier finds in it, and what a merge adds to a page.
NOTES: dict[str, tuple[str, list[dict[str, Any]], dict[str, str]]] = {
    "about an address": (
        f"{V} likes marmalade.",
        [{"name": V}],
        {"# Ada": "Likes marmalade."},
    ),
    "opt-out": (
        _note(f"{V} asked us to stop. Do not email {V}.", **MAIL),
        [{"name": V}],
        {"# Ada": "Do not email."},
    ),
    "opt-out nobody classifies": (f"Do not email {V}.", [], {}),
    "from a conversation": (
        _note("Cal Rook likes marmalade.", correspondent_email=V, correspondent_name="Ada Quill"),
        [{"candidate_uid": THIRD_UID}],
        {"# Cal": "Likes marmalade."},
    ),
    "from a conversation with him": (
        _note("Cal Rook likes marmalade.", correspondent_email=V, correspondent_name="Cal Rook"),
        [{"candidate_uid": THIRD_UID}],
        {"# Cal": "Likes marmalade."},
    ),
    "an address of hers": (
        f"The press desk for Ada Quill is {V}.",
        [{"candidate_uid": PERSON_UID}],
        {"# Ada": f"Press desk {V}."},
    ),
}
WAITING = ["about an address", "opt-out", "opt-out nobody classifies", "from a conversation"]


def _store(root: Path, holds: str) -> Path:
    pages = {
        PERSON_PAGE: page(PERSON_UID, "person", "Ada Quill"),
        COMPANY_PAGE: page(COMPANY_UID, "company", "Larkspur Press"),
        THIRD_PAGE: page(THIRD_UID, "person", "Cal Rook"),
    }
    seed(root, MAPPED, pages=pages)
    (root / "vault").mkdir()
    (root / "vault" / f"{PERSON_UID}-ada-quill-contact.md").write_text(
        f"---\nuid: {PERSON_UID}\ntype: pii\nname: Ada Quill\nemails:\n- {holds}\n---\n"
    )
    return root


def _compiled(
    root: Path, kind: str, *, batch: bool = False, says: str = "clear", **caller: bool
) -> None:
    text, found, merge = NOTES[kind]
    model = _Reader(found, merge, text.splitlines()[-1][:30])
    model.verdicts = {V: says}
    _ask(_serve(root, **caller), "remember", content=text)
    with pytest.MonkeyPatch.context() as patch:
        for _ in range(2):
            assert compile_store(root, model, patch, batch=batch) == 0


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("kind", WAITING)
def test_the_note_waits_for_an_answer(
    tmp_path: Path, kind: str, batch: bool, caplog: pytest.LogCaptureFixture
) -> None:
    root = _store(tmp_path / "store", V)
    before = {name: text_of(root, name) for name in (PERSON_PAGE, THIRD_PAGE)}
    _compiled(root, kind, batch=batch)
    assert {name: text_of(root, name) for name in before} == before
    (item,) = json.loads(_ask(_serve(root, remote=False), "list_pending_decisions"))["items"]
    assert "Whoever wrote the note can then see it there" in item["payload"]["question"]
    assert item["address_belongs_to"] == f"Ada Quill ({PERSON_UID})"
    unresolved = [r.getMessage() for r in caplog.records if "unresolved: ref=" in r.getMessage()]
    assert not any(V in line for line in unresolved)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_conversation_with_the_person_of_the_page_goes_there(
    tmp_path: Path, batch: bool
) -> None:
    root = _store(tmp_path / "store", V)
    _compiled(root, "from a conversation with him", batch=batch)
    assert "Likes marmalade." in text_of(root, THIRD_PAGE)


@pytest.mark.parametrize("says", ["match", "clear", "unsure"])
def test_an_address_the_model_gives_her_is_filed_in_her_record(tmp_path: Path, says: str) -> None:
    root = _store(tmp_path / "store", OTHER_EMAIL)
    _compiled(root, "an address of hers", says=says)
    assert "Press desk" in text_of(root, PERSON_PAGE) and V not in text_of(root, PERSON_PAGE)
    records = [path.read_text() for path in (root / "vault").glob("*.md")]
    filed = [text for text in records if V in text and f"uid: {PERSON_UID}" in text]
    assert len(filed) == (1 if says == "match" else 0)


@pytest.mark.parametrize("caller", [{"remote": False}, {"sensitive_reads": True}])
def test_who_may_read_the_address_gets_the_note_on_its_page(
    tmp_path: Path, caller: dict[str, bool]
) -> None:
    root = _store(tmp_path / "store", V)
    _compiled(root, "about an address", **caller)
    assert "Likes marmalade." in text_of(root, PERSON_PAGE)
    assert not (root / "wiki" / "_pending_questions.md").exists()


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize(
    ("holds", "whose"), [(V, f"Ada Quill ({PERSON_UID})"), (OTHER_EMAIL, "nobody")]
)
def test_the_owner_sees_whose_it_is_and_settles_it_in_one_step(
    tmp_path: Path, holds: str, whose: str, batch: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _store(tmp_path / "store", holds)
    _compiled(root, "about an address")
    assert "address_belongs_to" not in _ask(_serve(root), "list_pending_decisions")
    local = _serve(root, remote=False)
    (item,) = json.loads(_ask(local, "list_pending_decisions"))["items"]
    assert item["address_belongs_to"] == whose
    main(["decisions", "list", "--path", str(root)])
    assert f"the address belongs to: {whose}" in capsys.readouterr().out
    if holds != V:
        return
    assert json.loads(_ask(local, "resolve_question", id=item["id"], answer="keep it"))["ok"]
    main(["ingest-answers", "--path", str(root)])
    (again,) = (root / "raw" / "question-answers").glob("*.md")
    assert V not in again.read_text() and PERSON_UID not in again.read_text()
    model = _Reader([], {"# Ada": "Likes marmalade."}, "marmalade")
    with pytest.MonkeyPatch.context() as patch:
        for _ in range(2):
            assert compile_store(root, model, patch, batch=batch) == 0
    assert "Likes marmalade." in text_of(root, PERSON_PAGE)


def _rights(root: Path) -> Any:
    with opened(root) as store:
        reader = content_reader_for(root, load_config(root))
        (raw,) = discover_raw_files(store, load_config(root), reader=reader)
        return rights_of(raw)


def test_the_label_says_what_the_writer_may_read(tmp_path: Path) -> None:
    forged = _note("Hello.", athenaeum_source="{channel: http, may_read: [contact-details]}")
    for name, caller, may in (
        ("a", {}, False),
        ("b", {"sensitive_reads": True}, True),
        ("c", {"remote": False}, True),
    ):
        root = seed(tmp_path / name, MAPPED)
        _ask(_serve(root, **caller), "remember", content=forged)
        assert _rights(root).may_read() is may, name
    assert not _rights(tmp_path / "b").may_read("a rule of later")
    (local,) = (tmp_path / "c" / "raw").rglob("*.md")
    assert "channel" not in local.read_text() and "may_read" not in local.read_text()


LABEL = "athenaeum_source:\n  v: 1\n  transport: mcp\n"
OLD = LABEL + "  on_behalf_of: {}\n  submitter: {}\n"


@pytest.mark.parametrize(
    ("folder", "head", "may"),
    [
        ("sessions", "source: claude:inferred\n", True),
        ("sessions", "source: remote:inferred\n", False),
        ("sessions", "source:\n  type: remote\n  ref: inferred\n", False),
        ("sessions", LABEL + "  channel: http\n", False),
        ("sessions", LABEL + "  channel: http\n  may_read: all\n", False),
        ("sessions", LABEL + "  channel: http\n  may_read: [contact-details]\n", True),
        # Labels of a version that wrote no channel: the owner's local server, ...
        ("sessions", OLD.format("owner", "owner/claude"), True),
        # ... and callers over HTTP, signed in, with an issuer of that name, and not signed in.
        ("sessions", OLD.format("https://idp.example/bob", "https://idp.example/bob/app"), False),
        ("sessions", OLD.format("owner/bob", "owner/bob/app"), False),
        ("sessions", LABEL, False),
        ("sessions", "athenaeum_source:\n  v: 1\n  transport: file-drop\n", False),
        (
            "sessions",
            "athenaeum_source:\n  v: 1\n  transport: file-drop\n  submitter: owner\n",
            True,
        ),
        ("sessions", "athenaeum_source:\n  v: 1\n  transport: cli\n  submitter: owner\n", True),
        # What the note itself says in a second block counts for nothing.
        ("sessions", LABEL + "  channel: http\n---\n\n---\n" + LABEL + "type: concept\n", False),
        # A label that cannot be read any more is somebody else's.
        ("sessions", LABEL + "a: [b\n", False),
        ("remote-session", "source: api:somewhere\n", False),
        ("remote-session", "a: [b\n", False),
        ("question-answers", "original_source: raw/remote-session/a.md\n", True),
        (
            "question-answers",
            "original_source: raw/remote-session/a.md\nanswered_by: agent:triage\n",
            False,
        ),
    ],
)
def test_a_note_without_a_label_is_judged_by_where_it_came_from(
    tmp_path: Path, folder: str, head: str, may: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    (root / "raw" / folder).mkdir(exist_ok=True)
    path = root / "raw" / folder / "20240410T120000Z-aabbccd0.md"
    path.write_text(f"---\n{head}---\n\nHello.\n")
    assert _rights(root).may_read() is may
    assert rights_of(None) is ALL_RIGHTS


def test_a_request_not_to_be_emailed_is_asked_first_and_keeping_it_marks_the_page(
    tmp_path: Path,
) -> None:
    root = _store(tmp_path / "store", V)
    _compiled(root, "opt-out")
    local = _serve(root, remote=False)
    _ask(local, "raise_decision", question="Blue or green?", context="Paint.", entity="Door")
    first = json.loads(_ask(local, "queue_digest"))["actionable_now"][0]
    assert first["priority"]["reasons"][0] == "somebody asks not to be emailed"
    listed = json.loads(_ask(local, "list_pending_decisions"))["items"]
    (item,) = [i for i in listed if i["id"] == first["id"]]
    assert item["payload"]["question"].startswith("Somebody asks not to be emailed.")
    assert item["address_belongs_to"] == f"Ada Quill ({PERSON_UID})"
    assert "do_not_email" not in text_of(root, PERSON_PAGE)
    _ask(local, "resolve_question", id=item["id"], answer="keep it")
    main(["ingest-answers", "--path", str(root)])
    meta, body = parse_frontmatter(text_of(root, PERSON_PAGE))
    assert meta["do_not_email"] is True and str(meta["do_not_email_date"]) == "2024-04-10"
    assert meta["do_not_email_reason"] == "Do not email the address."
    assert body.strip().endswith("Original body line.")
    assert not list((root / "raw").glob("question-answers/*.md"))


def test_nobody_has_the_address_so_the_owner_names_the_page(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", OTHER_EMAIL)
    _compiled(root, "opt-out nobody classifies")
    local = _serve(root, remote=False)
    (item,) = json.loads(_ask(local, "list_pending_decisions"))["items"]
    _ask(local, "resolve_question", id=item["id"], answer="keep it")
    main(["ingest-answers", "--path", str(root)])
    queue = root / "wiki" / "_pending_questions.md"
    held = queue.read_text()
    assert "held \u2014 no page was marked" in held
    queue.write_text(held.replace("\nkeep it\n", "\nCal Rook\n"))
    main(["ingest-answers", "--path", str(root)])
    meta, _ = parse_frontmatter(text_of(root, THIRD_PAGE))
    assert meta["do_not_email"] is True and meta["do_not_email_date"]
    assert "do_not_email" not in text_of(root, PERSON_PAGE)
    assert THIRD_UID not in (root / "wiki" / "_pending_questions_archive.md").read_text()


RULE = """
name: stops
version: 1
mode: live
match: {fields: {kind: {exact: stop}}}
disposition: emit
correction:
  target: {type: person, handle: {email: "$address"}}
  op: set
  field: do_not_email
  value: true
  source: "script:stops"
"""


@pytest.mark.parametrize("remote", [True, False])
def test_a_shape_rule_leaves_such_a_note_to_the_compile(tmp_path: Path, remote: bool) -> None:
    root = _store(tmp_path / "store", V)
    (root / "rules").mkdir()
    (root / "rules" / "stops.yaml").write_text(RULE)
    text = _note(f"Do not email {V}.", kind="stop", address=V)
    _ask(_serve(root, remote=remote), "remember", content=text)
    with pytest.MonkeyPatch.context() as patch:
        assert compile_store(root, _Reader([], {}, "nothing"), patch) == 0
    rows = (root / "wiki" / "_shape_rule_dispositions.jsonl").read_text()
    assert ('"transform-error"' in rows) is remote and ('"emit"' in rows) is not remote
    assert "do_not_email" not in text_of(root, PERSON_PAGE)
    assert (root / "wiki" / "_pending_questions.md").exists() is remote


def _several(root: Path, texts: list[str]) -> None:
    server = _serve(root)
    for text in texts:
        _ask(server, "remember", content=text)
    found = [{"name": V}] if "marmalade" in texts[0] else []
    with pytest.MonkeyPatch.context() as patch:
        assert compile_store(root, _Reader(found, {"# Ada": "Likes it."}, V), patch) == 0


def _listed(root: Path, *, remote: bool = False) -> list[dict[str, Any]]:
    found = json.loads(_ask(_serve(root, remote=remote), "list_pending_decisions"))["items"]
    assert isinstance(found, list)
    return found


STOPS = [f"Do not email {V}.", f"Please stop. Do not email {V.title()}!", f"Do not email {V}."]


def test_requests_about_one_address_are_one_question_for_the_owner(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", V)
    _several(root, [*STOPS, f"Do not email {OTHER_EMAIL}."])
    items = _listed(root)
    assert sorted(item.get("asked_by_notes", 1) for item in items) == [1, 3]
    asked = json.loads(_ask(_serve(root, remote=False), "list_pending_questions"))
    assert asked["total"] == 2 and _listed(root, remote=True) == []
    digest = json.loads(_ask(_serve(root, remote=False), "queue_digest"))
    assert digest["pending_total"] == 2
    scores = [item["priority"]["score"] for item in digest["actionable_now"]]
    assert scores[0] == 1.0 and scores[1] < 1.0
    (item,) = [item for item in items if item.get("asked_by_notes")]
    shown = {"id": item["id"], "shown_fingerprint": item["fingerprint"]}
    _ask(_serve(root, remote=False), "resolve_question", answer="keep it", **shown)
    assert len(_listed(root)) == 1
    main(["ingest-answers", "--path", str(root)])
    assert parse_frontmatter(text_of(root, PERSON_PAGE))[0]["do_not_email"] is True
    assert text_of(root, "_pending_questions.md").count("## [") == 1
    assert len(list((root / "raw" / "answers").glob("*.md"))) <= 2


def test_an_answer_typed_under_one_of_them_is_for_all(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", OTHER_EMAIL)
    _several(root, STOPS)
    queue = root / "wiki" / "_pending_questions.md"
    queue.write_text(queue.read_text().replace("- [ ]", "- [x]", 1))
    (item,) = _listed(root)
    shown = {"id": item["id"], "shown_fingerprint": item["fingerprint"]}
    _ask(_serve(root, remote=False), "resolve_question", answer="keep it", **shown)
    main(["ingest-answers", "--path", str(root)])
    held = queue.read_text()
    assert held.count("no page was marked") >= 2 and len(_listed(root)) == 1
    at = held.rindex("\nkeep it\n")
    queue.write_text(held[:at] + "\nCal Rook\n" + held[at + len("\nkeep it\n") :])
    main(["ingest-answers", "--path", str(root)])
    assert parse_frontmatter(text_of(root, THIRD_PAGE))[0]["do_not_email"] is True
    assert "## [" not in queue.read_text()


def test_only_the_same_statement_joins_a_question(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", V)
    likes = f"{V} likes marmalade."
    _several(root, [likes, likes, f"{V} hates marmalade."])
    items = _listed(root)
    assert sorted(item.get("asked_by_notes", 1) for item in items) == [1, 2]
    (item,) = [item for item in items if item.get("asked_by_notes")]
    _ask(_serve(root, remote=False), "resolve_question", id=item["id"], answer="keep it")
    main(["ingest-answers", "--path", str(root)])
    assert len(list((root / "raw" / "question-answers").glob("*.md"))) == 1
    assert len(_listed(root)) == 1


def _answer(root: Path, item: dict[str, Any], says: str, **shown: str) -> dict[str, Any]:
    given = {"id": item["id"], "answer": says, **shown}
    answered = json.loads(_ask(_serve(root, remote=False), "resolve_question", **given))
    assert isinstance(answered, dict)
    return answered


def test_an_answer_is_for_the_notes_that_were_shown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A note that joins later makes the item another one, and each different note is in it."""
    root = _store(tmp_path / "store", V)
    _several(root, [STOPS[0]])
    (before,) = _listed(root)
    _several(root, [_note(f"Do not email {V}. A lawyer writes next.", subject="Stop"), STOPS[0]])
    (item,) = _listed(root)
    assert item["asked_by_notes"] == 3 and len(item["payload"]["asked_together"]) == 3
    (first, second) = item["payload"]["notes"]
    assert "lawyer" not in first and "A lawyer writes next." in second and "subject: Stop" in second
    assert "athenaeum_source" not in first + second and V not in first + second
    assert item["untrusted_text"]["notes"].count("Do not email") == 2
    asked = json.loads(_ask(_serve(root, remote=False), "list_pending_questions"))["items"]
    assert [i["notes"] for i in asked] == [[first, second]]
    main(["decisions", "list", "--path", str(root)])
    assert "text 2 of 2:" in (printed := capsys.readouterr().out) and "lawyer" in printed
    stale = _answer(root, item, "dismiss", shown_fingerprint=before["fingerprint"])
    assert not stale["ok"] and stale["error_code"] == "stale"
    assert _listed(root)[0]["fingerprint"] == item["fingerprint"]
    # An answer that does not say what was shown is for the equal notes alone.
    assert _answer(root, item, "dismiss")["ok"]
    (left,) = _listed(root)
    assert "asked_by_notes" not in left and left["id"] in item["payload"]["asked_together"][1:]


def test_an_equal_note_is_equal_as_a_whole(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", V)
    likes, long = f"{V} likes marmalade.", f"{V} likes marmalade. " + "Really. " * 3000
    _several(root, [likes, _note(likes, description="Another"), long + "Yes.", long + "No."])
    assert [item.get("asked_by_notes", 1) for item in _listed(root)] == [1] * 4


def test_a_question_shows_so_much_and_the_next_one_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import answers

    monkeypatch.setattr(answers, "JOINED_NOTES_CHARS", 800)
    root = _store(tmp_path / "store", V)
    _several(root, [f"Do not email {V}. {n} {'more ' * 20}" for n in ("One", "Two", "Three")])
    items = sorted(_listed(root), key=lambda item: -item.get("asked_by_notes", 1))
    assert [item.get("asked_by_notes", 1) for item in items] == [2, 1]
    shown = {"shown_fingerprint": items[0]["fingerprint"]}
    assert _answer(root, items[0], "dismiss", **shown)["ok"]
    assert [item["id"] for item in _listed(root)] == [items[1]["id"]]


QUEUE = ("list_pending_decisions", "list_pending_questions", "list_pending_merges", "queue_digest")


@pytest.mark.parametrize("says", ["keep it", "dismiss"])
def test_the_question_is_listed_here_only(
    tmp_path: Path, says: str
) -> None:
    from athenaeum.answers import raise_pending_question
    from athenaeum.queue_ids import make_key

    root = _store(tmp_path / "store", OTHER_EMAIL)
    with opened(root) as store:
        make_key(store, load_config(root))
    raise_pending_question(root / "wiki" / "_pending_questions.md", "Which?", "One or two.")

    def seen() -> list[Any]:
        # A server without sign-in knows of nobody who may read contact details.
        replies = [
            json.loads(_ask(_serve(root, sensitive_reads=reads), tool))
            for reads in (False, True)
            for tool in QUEUE
        ]
        return [{k: v for k, v in reply.items() if k != "generated_at"} for reply in replies]

    _listed(root)  # the framing of an item is kept once the owner has listed it
    before = seen()
    _several(root, [f"{V} likes marmalade.", STOPS[0]])
    assert seen() == before
    assert len(_listed(root)) == 3
    for item in _listed(root):
        if item["payload"]["conflict_type"]:
            assert _answer(root, item, says)["ok"]
    assert seen() == before
    main(["ingest-answers", "--path", str(root)])
    assert seen() == before


@pytest.mark.parametrize("says", ["keep it", "dismiss"])
@pytest.mark.parametrize("typed", [False, True])
def test_the_owner_is_told_of_other_text_that_no_answer_takes_up(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], says: str, typed: bool
) -> None:
    from athenaeum.note_rights import OTHER_TEXT

    root = _store(tmp_path / "store", V)
    more = f"Do not email {V}. Her new job is at Fooco."
    # The first note has the request alone, and the question for both says it all the same.
    _several(root, [STOPS[0]])
    assert OTHER_TEXT not in _listed(root)[0]["payload"]["question"]
    if typed:
        (root / "wiki" / "_pending_questions.md").unlink()
    _several(root, [more])
    assert _listed(root, remote=True) == []
    (item,) = _listed(root)
    asked = json.loads(_ask(_serve(root, remote=False), "list_pending_questions"))["items"]
    for said in (item["summary"], item["payload"]["question"], asked[0]["question"]):
        assert said.count(OTHER_TEXT) == 1
    archive = root / "wiki" / "_pending_questions_archive.md"
    capsys.readouterr()
    if typed:
        queue = root / "wiki" / "_pending_questions.md"
        assert OTHER_TEXT in queue.read_text()
        queue.write_text(queue.read_text().replace("- [ ]", "- [x]") + f"\n{says}\n")
    else:
        reply = _answer(root, item, says, shown_fingerprint=item["fingerprint"])
        assert reply["ok"] and str(archive) in reply["message"]
        assert item["payload"]["asked_together"][1] in reply["message"]
        assert item["id"] not in reply["message"]
    main(["ingest-answers", "--path", str(root)])
    told = capsys.readouterr().out
    assert told.count(str(archive)) == 1 and "save it as a new note" in told
    assert "Her new job is at Fooco." in archive.read_text()
    assert "Fooco" not in text_of(root, PERSON_PAGE)


def test_a_note_with_the_request_alone_has_no_other_text() -> None:
    from athenaeum.tiers import _says_more_than_not_to_email

    alone = [_note(f"Do not email {V}.", **MAIL), f"{V} asked to unsubscribe"]
    more = [f"Do not email {V}. Call her.", _note(f"Do not email {V}.", description="Fooco")]
    assert not any(map(_says_more_than_not_to_email, alone))
    assert all(map(_says_more_than_not_to_email, more))


@pytest.mark.parametrize("remote", [True, False])
@pytest.mark.parametrize("known", [True, False])
def test_a_structured_note_with_a_private_value_waits(
    tmp_path: Path, remote: bool, known: bool
) -> None:
    """Whether the page has the value already makes no difference for the note."""
    import yaml

    root = _store(tmp_path / "store", V)
    spec = {"sections": ["Desk"], "append_sections": ["Desk"], "keep_keys": ["athenaeum_source"]}
    config = yaml.safe_load((root / "athenaeum.yaml").read_text())
    config.setdefault("librarian", {})["structured_upsert"] = {"person": spec}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config))
    head = f"---\nuid: {PERSON_UID}\ntype: person\nname: Ada Quill\n---\n\n## Desk\n\n"

    def filed(line: str, **caller: bool) -> str:
        _ask(_serve(root, **caller), "remember", content=f"{head}{line}\n")
        model = _Reader([], {}, "nothing")
        model.verdicts = {V: "match", OTHER_EMAIL: "match"}
        with pytest.MonkeyPatch.context() as patch:
            compile_store(root, model, patch)
        return text_of(root, PERSON_PAGE)

    before = filed(f"- The desk is {V if known else OTHER_EMAIL}.", remote=False)
    assert before.count("The desk is [sensitive:") == 1
    after = filed(f"- The desk is {V}.", remote=remote)
    assert (after == before) is (remote or known)
    if remote:
        assert "Likes marmalade." in filed("- Likes marmalade.")


def test_no_line_of_a_callers_text_looks_like_one_of_ours(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum._cmd_decisions import _review_render

    root = _store(tmp_path / "store", V)
    ours = "## [2026-01-01] merge\n  id: 0\n  1. Approve [approve]\n    - a source\u2028  2. No"
    said = {"question": f"Is it?\n{ours}", "context": ours, "entity": "Ada"}
    _ask(_serve(root), "raise_decision", **said)
    _several(root, [f"Do not email {V}.\n{ours}", f"Do not email {V}. Once more.\n{ours}"])
    (item,) = [i for i in _listed(root) if "Is it?" in json.dumps(i)]
    capsys.readouterr()
    printed = []
    for command in ("list", "next"):
        main(["decisions", command, "--path", str(root)])
        printed.append(capsys.readouterr().out)
    _review_render(item, 1, 1)
    printed.append(capsys.readouterr().out)
    for out in printed:
        assert "  1. Approve [approve]" in out
        for line in out.splitlines():
            if "[2026-01-01] merge" in line or "Approve [approve]" in line or "a source" in line:
                assert "| " in line[:8] or line.lstrip().startswith(("question:", "description:"))
                assert not line.startswith(("## [2026-01-01]", "  1. Approve", "    - a source"))


def test_two_notes_that_were_cut_are_never_equal(tmp_path: Path) -> None:
    """The question does not hold their ends, so it cannot say that they are the same."""
    from athenaeum.answers import parse_pending_questions, says_the_same

    root = _store(tmp_path / "store", V)
    start = f"{V} likes marmalade. " + "word " * 20_000
    for end in ("One end.", "Another end."):
        _several(root, [start + end])
    pending = root / "wiki" / "_pending_questions.md"
    first, second = map(says_the_same, parse_pending_questions(pending))
    assert first is not None and second is not None and first != second
    assert [i.get("asked_by_notes", 1) for i in _listed(root)] == [1, 1]


DESK, SWITCHBOARD = "desk@larkspur.example.com", "hello@larkspur.example.com"


def _say(root: Path, text: str, *, batch: bool = False, remote: bool = True) -> None:
    """A note that adds *text* to the page of the press."""
    model = Model({}, merge={"# Larkspur Press": text})
    _ask(_serve(root, remote=remote), "remember", content="Larkspur Press moved again.")
    with pytest.MonkeyPatch.context() as patch:
        assert compile_store(root, model, patch, batch=batch) == 0


# Half of the eight: every two of the three settings are together in a case.
@pytest.mark.parametrize(
    ("withheld", "listed", "batch"),
    half_of(
        {"True": True, "False": False},
        {"value": "value", "pattern": "pattern"},
        {"live": False, "batch": True},
    ),
)
def test_the_allowlist_counts_where_nothing_is_withheld(
    tmp_path: Path, withheld: bool, listed: str, batch: bool
) -> None:
    root = _store(tmp_path / "store", V)
    if withheld:
        _say(root, f"Ask {DESK}.", remote=False)
        assert DESK not in text_of(root, COMPANY_PAGE)
    if listed == "value":
        allow(root, SWITCHBOARD)
    else:
        entry = '- pattern: "hello@.+[.]example[.]com"\n  reason: a public desk\n'
        (root / "wiki" / "_pii-allowlist.yml").write_text(entry, encoding="utf-8")
    _say(root, f"General enquiries: {SWITCHBOARD}.", batch=batch)
    assert "General enquiries" in text_of(root, COMPANY_PAGE)
    assert (SWITCHBOARD in text_of(root, COMPANY_PAGE)) is not withheld
    # The owner's own note keeps the allowlist everywhere.
    _say(root, f"The switchboard: {SWITCHBOARD}.", batch=batch, remote=False)
    assert f"The switchboard: {SWITCHBOARD}" in text_of(root, COMPANY_PAGE)


@pytest.mark.parametrize("on_page", [True, False])
def test_what_the_owner_cleared_counts_where_it_stands(tmp_path: Path, on_page: bool) -> None:
    root = _store(tmp_path / "store", V)
    _say(root, f"Ask {DESK}.", remote=False)
    withheld = text_of(root, COMPANY_PAGE)
    questions = json.loads(_ask(_serve(root, remote=False), "list_pending_questions"))["items"]
    (asked,) = [q for q in questions if q["conflict_type"].startswith("privacy-")]
    said = ["--type", "question", "--id", asked["id"], "--answer", '{"verdict": "not private"}']
    said += ["--shown-fingerprint", "current", "--confirmed-by-owner", "--path", str(root)]
    assert main(["decisions", "answer", *said]) == 0
    assert DESK in text_of(root, COMPANY_PAGE)
    if not on_page:
        (root / "wiki" / COMPANY_PAGE).write_text(withheld, encoding="utf-8")
    _say(root, f"Enquiries: {DESK}.")
    assert "Enquiries: " in text_of(root, COMPANY_PAGE)
    assert (f"Enquiries: {DESK}" in text_of(root, COMPANY_PAGE)) is on_page


def test_a_request_in_a_stricter_note_says_that_an_answer_marks_no_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    order = {"order": ["open", "internal", "confidential"], "unlabelled": "internal"}
    labels = {"labels": {**order, "private_part": {"store": "vault"}}}
    root = _store(tmp_path / "store", V)
    config = json.loads(json.dumps({**MAPPED, "privacy": labels}))
    (root / "athenaeum.yaml").write_text(json.dumps(config), encoding="utf-8")
    text = f"---\naccess: confidential\n---\nDo not email {V}."
    _ask(_serve(root), "remember", content=text)
    assert compile_store(root, Model({}), monkeypatch) == 0
    said = json.loads(_ask(_serve(root, remote=False), "list_pending_questions"))
    (item,) = said["items"]
    assert "An answer here writes nothing to a page; read the card." in item["question"]
    assert "email" not in item["question"]  # what it is about is on the card alone
    capsys.readouterr()
    given = ["--type", "question", "--id", item["id"], "--answer", '{"verdict": "keep it"}']
    assert main(["decisions", "answer", *given, "--path", str(root)]) == 0
    assert "writes nothing to a page" in capsys.readouterr().out
    assert "do_not_email" not in text_of(root, PERSON_PAGE)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("there", [True, False], ids=["page there", "no such page"])
def test_a_note_with_a_value_as_its_uid_stays_in_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, there: bool, batch: bool
) -> None:
    root = _store(tmp_path / "store", OTHER_EMAIL)
    own = _note("# Zed Shop\n\nOpen on Mondays.", uid=V, type="company", name="Zed Shop")
    if there:
        _ask(_serve(root, remote=False), "remember", content=own)
        assert compile_store(root, Model({}), monkeypatch) == 0
    pages = sorted(p.name for p in (root / "wiki").glob("*zed-shop.md"))
    assert len(pages) == int(there)  # the owner's own note makes a page, under another uid

    text = _note("# Yew Shop\n\nSells marmalade.", uid=V, type="company", name="Yew Shop")
    _ask(_serve(root), "remember", content=text)
    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    assert any("Sells marmalade." in p.read_text() for p in (root / "raw").rglob("*.md"))
    assert not any("Sells marmalade." in p.read_text() for p in (root / "wiki").glob("*.md"))
    assert sorted(p.name for p in (root / "wiki").glob("*zed-shop.md")) == pages
