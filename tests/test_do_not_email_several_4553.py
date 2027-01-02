# SPDX-License-Identifier: Apache-2.0
"""A request not to be emailed in a note that names several addresses (athenaeum#4553).

Every person, organisation and address is invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import tier0_marks
from athenaeum.cli import main
from athenaeum.models import parse_frontmatter
from athenaeum.pii import detect_do_not_email_fact, find_do_not_email_request
from athenaeum.storage import ReadOnlySurfaceError
from tests.privacy_support import (
    COMPANY_PAGE,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    Model,
    compile_store,
    once_each,
    page,
    text_of,
)
from tests.test_note_rights import (
    OTHER_EMAIL,
    THIRD_PAGE,
    THIRD_UID,
    V,
    _answer,
    _ask,
    _listed,
    _note,
    _Reader,
    _serve,
    _store,
)

BO = "bo.lark@far.example.com"
BOTH = f"Do not email {V} or {BO}."
INSTEAD = f"Do not email Ada Quill at {V}, write to Cal Rook at {BO} instead."
MAIL = f"From: Ada <{V}>\nTo: Bo <{BO}>\n\n"
TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
WRITERS = pytest.mark.parametrize("remote", [False, True], ids=["owner", "remote"])
OWNER_AND_REMOTE = [pytest.param(False, id="owner"), pytest.param(True, id="remote")]


def _compile(
    root: Path,
    *texts: str,
    found: list[dict[str, Any]] | None = None,
    batch: bool = False,
    remote: bool = False,
) -> None:
    """Save *texts* and run twice; the classifier finds *found* in a note with a request."""
    for text in texts:
        _ask(_serve(root, remote=remote), "remember", content=text)
    with pytest.MonkeyPatch.context() as patch:
        for _ in range(2):
            model = _Reader(found or [], {}, "ot email")
            assert compile_store(root, model, patch, batch=batch) == 0


def _marked(root: Path) -> list[str]:
    pages = (PERSON_PAGE, THIRD_PAGE)
    return [p for p in pages if parse_frontmatter(text_of(root, p))[0].get("do_not_email")]


def _ingest(root: Path) -> None:
    main(["ingest-answers", "--path", str(root)])


#: Each wording for each writer in each transport: "instead" leaves one address the request
#: can be about, and whether that one's page is marked already is read with the writer's
#: rights. What the classifier finds alternates, so that each transport and writer has both.
_ONE_QUESTION = [
    pytest.param(
        batch, remote, text, count, [{"name": V}, {"name": BO}] if (t + b + r) % 2 else [],
        id=f"{said}-{'batch' if batch else 'live'}-{'remote' if remote else 'owner'}-"
        f"{'the addresses' if (t + b + r) % 2 else 'nothing'}",
    )
    for t, (said, text, count) in enumerate(
        [
            ("both", BOTH, 2),
            ("instead", INSTEAD, 2),
            ("three", f"Do not email {V}, {BO} or {OTHER_EMAIL}.", 3),
        ]
    )
    for b, batch in enumerate((False, True))
    for r, remote in enumerate((False, True))
]  # fmt: skip


@pytest.mark.parametrize(("batch", "remote", "text", "count", "found"), _ONE_QUESTION)
def test_one_question_for_the_note(
    tmp_path: Path, batch: bool, remote: bool, text: str, count: int, found: list[dict[str, Any]]
) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, text, found=found, batch=batch, remote=remote)
    (item,) = _listed(root)
    question = item["payload"]["question"]
    assert question.startswith("Somebody asks not to be emailed.") and f"{count} email" in question
    assert "keep it" not in question and item["priority"]["score"] == 1.0
    owners = f"in the order of the note: Ada Quill ({PERSON_UID}); nobody"
    assert item["address_belongs_to"].startswith(owners)
    queue = text_of(root, "_pending_questions.md")
    assert queue.count("## [") == 1 and V not in queue and BO not in queue
    assert _marked(root) == []
    server = _serve(root, remote=False)
    shown = _ask(server, "list_pending_decisions", include_sensitive=True)
    assert V in shown and BO in shown
    if remote:
        assert _listed(root, remote=True) == []


@TRANSPORTS
@WRITERS
def test_it_is_asked_when_the_model_finds_somebody_and_writes_nothing(
    tmp_path: Path, batch: bool, remote: bool
) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, INSTEAD, found=[{"candidate_uid": THIRD_UID}], batch=batch, remote=remote)
    (item,) = _listed(root)
    assert "2 email addresses" in item["payload"]["question"] and _marked(root) == []


@TRANSPORTS
@WRITERS
def test_the_drop_log_still_lists_the_note(tmp_path: Path, batch: bool, remote: bool) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, BOTH, batch=batch, remote=remote)
    (row,) = (root / "wiki" / "_drops.jsonl").read_text().splitlines()
    assert json.loads(row)["stage"] == "classify" and V not in row and BO not in row


#: Each answer once; the writer of the note, whom reading an answer does not depend on, goes
#: round beside them.
@once_each(
    **{
        "says,pages": [
            pytest.param("Ada Quill", [PERSON_PAGE], id="one"),
            pytest.param("Ada Quill\nCal Rook", [PERSON_PAGE, THIRD_PAGE], id="two lines"),
            pytest.param("ada quill and Cal Rook.", [PERSON_PAGE, THIRD_PAGE], id="and"),
            pytest.param("Ada Quill\nAda Quill", [PERSON_PAGE], id="twice"),
            pytest.param("dismiss", [], id="dismiss"),
            pytest.param("Dismiss, we settled it by phone", [], id="dismiss with words"),
        ],
        "remote": OWNER_AND_REMOTE,
    }
)
def test_the_answer_marks_the_pages_it_names(
    tmp_path: Path, remote: bool, says: str, pages: list[str]
) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, _note(INSTEAD, observed_at="2024-04-10"), remote=remote)
    (item,) = _listed(root)
    assert _answer(root, item, says)["ok"]
    _ingest(root)
    assert _marked(root) == pages and _listed(root) == []
    assert "## [" not in text_of(root, "_pending_questions.md")
    for name in pages:
        meta, _ = parse_frontmatter(text_of(root, name))
        assert str(meta["do_not_email_date"]) == "2024-04-10"
        assert item["id"] in meta["do_not_email_reason"]
        assert "Rook" not in meta["do_not_email_reason"]
    _compile(root)
    assert _listed(root) == [] and _marked(root) == pages


@pytest.mark.parametrize("says", ["keep it", "Ada Quill\nNobody Known", V])
def test_an_answer_that_names_no_page_marks_nobody(tmp_path: Path, says: str) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, BOTH)
    (item,) = _listed(root)
    _answer(root, item, says)
    _ingest(root)
    queue = root / "wiki" / "_pending_questions.md"
    assert _marked(root) == [] and "held \u2014 no page was marked" in queue.read_text()
    queue.write_text(queue.read_text().replace(f"\n{says}\n", "\nAda Quill\n"))
    _ingest(root)
    assert _marked(root) == [PERSON_PAGE]


def test_two_notes_about_others_are_two_questions(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, BOTH, BOTH, f"Do not email {OTHER_EMAIL} or {BO}.", remote=True)
    items = _listed(root)
    assert sorted(item.get("asked_by_notes", 1) for item in items) == [1, 2]
    (item,) = [item for item in items if item.get("asked_by_notes")]
    _answer(root, item, "Ada Quill", shown_fingerprint=item["fingerprint"])
    _ingest(root)
    assert len(_listed(root)) == 1 and _marked(root) == [PERSON_PAGE]


def test_the_rest_of_the_owners_note_is_still_asked_about(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, f"{BOTH} {BO} moved to Fooco.", found=[{"name": BO}])
    asked = [item["payload"]["question"] for item in _listed(root)]
    assert len(asked) == 2
    assert sum("resolves to no known entity" in question for question in asked) == 1


def test_another_writer_is_told_that_the_rest_is_not_taken_up(tmp_path: Path) -> None:
    from athenaeum.note_rights import OTHER_TEXT

    root = _store(tmp_path / "store", V)
    _compile(root, BOTH, f"{BOTH} Bo moved to Fooco.", remote=True)
    asked = [item["payload"]["question"] for item in _listed(root)]
    assert sorted(OTHER_TEXT in question for question in asked) == [False, True]


@TRANSPORTS
@pytest.mark.parametrize("found", [[], [{"name": V}]], ids=["nothing", "the address"])
def test_the_owners_note_with_one_address_is_not_lost(
    tmp_path: Path, batch: bool, found: list[dict[str, Any]]
) -> None:
    """No page has the address as its name, so none was marked without asking."""
    root = _store(tmp_path / "store", V)
    _compile(root, f"Do not email {V}.", found=found, batch=batch)
    (item,) = _listed(root)
    assert item["payload"]["question"].startswith("Somebody asks not to be emailed.")
    assert item["address_belongs_to"] == f"Ada Quill ({PERSON_UID})"
    assert V not in text_of(root, "_pending_questions.md") and _marked(root) == []
    _answer(root, item, "keep it")
    _ingest(root)
    assert _marked(root) == [PERSON_PAGE] and _listed(root) == []


@TRANSPORTS
def test_an_address_the_model_names_and_nobody_has_is_the_same_question(
    tmp_path: Path, batch: bool
) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, f"Do not email {BO}.", found=[{"name": BO}], batch=batch)
    (item,) = _listed(root)
    assert item["address_belongs_to"] == "nobody"
    _answer(root, item, "Cal Rook")
    _ingest(root)
    assert _marked(root) == [THIRD_PAGE]


def test_an_address_written_twice_is_one() -> None:
    fact = detect_do_not_email_fact(f"Do not email {BO}. Again: {BO.title()}")
    assert fact is not None and (fact.identifier, fact.reason) == (BO, f"Do not email {BO}.")
    assert detect_do_not_email_fact(BOTH) is None


def test_a_stricter_note_names_only_its_card(tmp_path: Path) -> None:
    order = {"order": ["open", "internal", "confidential"], "unlabelled": "internal"}
    labels = {"labels": {**order, "private_part": {"store": "vault"}}}
    root = _store(tmp_path / "store", V)
    (root / "athenaeum.yaml").write_text(json.dumps({**MAPPED, "privacy": labels}))
    _compile(root, f"---\naccess: confidential\n---\n{BOTH}", remote=True)
    (item,) = json.loads(_ask(_serve(root, remote=False), "list_pending_questions"))["items"]
    assert "An answer here writes nothing to a page; read the card." in item["question"]
    assert "email" not in item["question"]
    assert "Do not email" not in text_of(root, "_pending_questions.md")


@TRANSPORTS
def test_a_note_about_a_person_kept_private_is_not_quoted(tmp_path: Path, batch: bool) -> None:
    root = _store(tmp_path / "store", V)
    rule = {"name": "own", "select": {"page_type": "person"}, "to": {"store": "vault"}}
    (root / "athenaeum.yaml").write_text(json.dumps({**MAPPED, "privacy": {"rules": [rule]}}))
    found = [{"name": "Zed Yarrow", "entity_type": "person", "observations": "A person."}]
    _compile(root, f"Zed Yarrow: {BOTH}", found=found, batch=batch)
    queue = text_of(root, "_pending_questions.md")
    assert "a private page" in queue and "Zed" not in queue and "Do not email" not in queue


@pytest.mark.parametrize("text", [f"Bitte keine Mails an {V} oder {BO}.", f"No escribir a {V}."])
def test_a_request_in_another_language_is_not_known(tmp_path: Path, text: str) -> None:
    """The detector reads English only; such a note is in the drop log."""
    root = _store(tmp_path / "store", V)
    _ask(_serve(root, remote=False), "remember", content=text)
    with pytest.MonkeyPatch.context() as patch:
        assert compile_store(root, Model({}), patch) == 0
    assert _listed(root) == [] and (root / "wiki" / "_drops.jsonl").exists()


def _add(root: Path, uid: str, name: str, alias: str = "") -> str:
    text = page(uid, "person", name)
    if alias:
        text = text.replace("type: person", f"type: person\naliases:\n- {alias}")
    file = f"{uid}-{name.split()[0].lower()}.md"
    (root / "wiki" / file).write_text(text, encoding="utf-8")
    return file


def _is_marked(root: Path, file: str) -> bool:
    return bool(parse_frontmatter(text_of(root, file))[0].get("do_not_email"))


@pytest.mark.parametrize("alias", [False, True], ids=["name", "alias"])
@pytest.mark.parametrize("text", [INSTEAD, f"Do not email {BO}."], ids=["several", "one"])
def test_a_name_of_two_pages_marks_neither(tmp_path: Path, text: str, alias: bool) -> None:
    root = _store(tmp_path / "store", V)
    other = _add(root, "aaaa0007", *(("Adam Yew", "Ada Quill") if alias else ("Ada Quill",)))
    _compile(root, text, remote=True)
    # Two pages with one name are a question of their own.
    (item,) = [i for i in _listed(root) if "not to be emailed" in str(i["payload"])]
    _answer(root, item, "Ada Quill")
    _ingest(root)
    queue = root / "wiki" / "_pending_questions.md"
    held = queue.read_text()
    assert _marked(root) == [] and not _is_marked(root, other)
    assert f"{PERSON_UID}, aaaa0007" in held
    queue.write_text(held.replace("\nAda Quill\n", f"\nAda Quill ({PERSON_UID})\n"))
    _ingest(root)
    assert _marked(root) == [PERSON_PAGE] and not _is_marked(root, other)


@pytest.mark.parametrize(
    "says", [PERSON_UID, PERSON_UID.upper(), f"Ada Quill ({PERSON_UID})", "Quill, Ada"]
)
def test_the_form_of_the_listing_names_a_page(tmp_path: Path, says: str) -> None:
    root = _store(tmp_path / "store", V)
    others = [_add(root, "aaaa0008", "Quill"), _add(root, "aaaa0009", "Ada")]
    _compile(root, INSTEAD)
    (item,) = _listed(root)
    _answer(root, item, says)
    _ingest(root)
    assert _marked(root) == [PERSON_PAGE] and not any(_is_marked(root, o) for o in others)


def test_a_uid_under_another_name_marks_nobody(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, INSTEAD)
    (item,) = _listed(root)
    _answer(root, item, f"Cal Rook ({PERSON_UID})")
    _ingest(root)
    assert _marked(root) == [] and len(_listed(root)) == 1


@pytest.mark.parametrize("text", [INSTEAD, f"Do not email {BO}."], ids=["several", "one"])
def test_a_name_that_begins_like_a_dismissal_is_a_name(tmp_path: Path, text: str) -> None:
    root = _store(tmp_path / "store", V)
    skip = _add(root, "aaaa0005", "Skip Tanner")
    _compile(root, text, remote=True)
    (item,) = _listed(root)
    _answer(root, item, "Skip Taner")  # no such page: it is not dropped
    _ingest(root)
    queue = root / "wiki" / "_pending_questions.md"
    assert "held \u2014 no page was marked" in queue.read_text()
    queue.write_text(queue.read_text().replace("\nSkip Taner\n", "\nSkip Tanner\n"))
    _ingest(root)
    assert _is_marked(root, skip) and _listed(root) == []


ORDINARY = {
    "newsletter, two": f"Sale. You get this unless you opted out. {V} {BO}",
    "newsletter, one": f"Sale. You get this unless you opted out. {V}",
    "lease": f"Attendees {V}, {BO}. We opted out of the lease.",
    "passwords, two": MAIL + "Reminder: don't email passwords to anybody.",
    "passwords, one": f"From: {V}\n\nReminder: don't email passwords to anybody.",
    "signature": MAIL + "Confidential. You must not email this on.",
    "thread": MAIL + "Lunch on Tuesday.\n> please don't email the client before then",
    "you can opt out": f"Sale now on. You can opt out at any time. Write to {V} or {BO}.",
    "if you have opted out": f"If you have already opted out, ignore this. {V}, {BO}",
    "anyone who": f"Anyone who has opted out gets no mail. Questions: {V} or {BO}.",
    "us, use the form": f"Please don't email us; use the form. Press: {V} or {BO}",
    "us, at this mailbox": f"Do not email us at this mailbox. Press: {V} or {BO}",
    "customers who": f"We removed customers who opted out. Contact {V} or {BO}.",
    "people who": f"We keep a list of people who have opted out.\n\n{V}, {BO}",
    "dental plan": MAIL + "I asked to opt out of the dental plan. Lunch?",
    "me the file": MAIL + "Please do not email me the file.",
}
REQUESTS = {
    "next sentence": f"Ada and Bo wrote. Do not email them. They are {V} and {BO}.",
    "list": f"Do not email:\n\n- {V}\n- {BO}",
    "opted out": f"{V} and {BO} opted out of our newsletter.",
    "by the writer": MAIL + "Please do not email me again.",
    "second phrase": MAIL + f"Do not email this on.\n\nAlso, do not email {BO}.",
    "heading": f"## Do not email\n\n- Ada Quill {V}\n- Bo Lark {BO}",
    "line before the addresses": f"Do not email these people.\n\n{V}\n{BO}",
    "line before a list": f"Please do not email.\n\n1. {V}\n2. {BO}",
    "above": f"{V}\n{BO}\n\nDo not email the above addresses.",
    "us, before it": f"We are {V} and {BO}. Please do not email us.",
    "us, in the sentence": f"Do not email us at {V} or {BO}.",
    "people who, named": f"People who opted out: {V}, {BO}",
    "whoever opted out": f"Do not email people who opted out.\n\n- {V}\n- {BO}",
    "asked to opt out of mail": f"{V} and {BO} asked to opt out of our newsletter.",
    "not be contacted by email": f"{V} should not be contacted by email. {BO} is fine.",
    "not contact by email": f"We should not contact {V} or {BO} by email.",
    "not be emailed": f"{V} and {BO} must not be emailed.",
    "me large files": MAIL + "Don't email me large files, use the share.",
    "I opted out": MAIL + "I have opted out.",
    "I asked": MAIL + "I asked to unsubscribe last month.",
    "me or others": MAIL + "Please do not email me or my colleagues.",
    "me about": MAIL + "Please don't email me about offers.",
    "this address": MAIL + "Please do not email this address again.",
    "this email address": MAIL + "Please do not email this email address.",
    "out of hearing": f"{V} and {BO} have opted out of calls from us.",
    "abbreviations": f"Do not email Dr. Lark, Ph.D. at his address {V} or {BO}.",
    "curly": f"Don\u2019t email {V} or {BO}.",
}


@pytest.mark.parametrize("name", ORDINARY)
def test_an_ordinary_note_holds_no_request_near_an_address(name: str) -> None:
    """Each wording, by the detector a run asks; whole runs of some of them are below."""
    request = find_do_not_email_request(ORDINARY[name])
    if name == "you can opt out":
        assert request is None
        return
    assert request is not None and not request.near
    # One address that is only where to write to instead is asked about too (athenaeum#4589).
    assert not (request.instead and len(request.addresses) == 1)


#: A note with one address and with two, each sent both ways; one with no phrase like a
#: request; and what a message quotes, a signature and a list of people.
_ORDINARY_RUNS = {
    "newsletter, one": [False, True],
    "passwords, two": [False, True],
    "you can opt out": [False],
    "thread": [True],
    "signature": [False],
    "people who": [True],
}


@pytest.mark.parametrize(
    ("text", "batch"),
    [
        pytest.param(ORDINARY[name], batch, id=f"{name}-{'batch' if batch else 'live'}")
        for name, sent in _ORDINARY_RUNS.items()
        for batch in sent
    ],
)
def test_an_ordinary_note_is_not_asked_about_and_is_in_the_drop_log(
    tmp_path: Path, text: str, batch: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, text, batch=batch)
    assert _listed(root) == []
    capsys.readouterr()
    main(["drops", "list", "--path", str(root)])
    said = capsys.readouterr().out
    # What holds no phrase like a request at all has the row of the note alone.
    rows = 0 if text == ORDINARY["you can opt out"] else 1
    assert said.count("not clearly one of the addresses in it") == rows
    assert V not in said


@TRANSPORTS
def test_it_is_in_the_drop_log_when_the_rest_went_to_a_page(tmp_path: Path, batch: bool) -> None:
    root = _store(tmp_path / "store", V)
    text = "Larkspur Press moved. " + ORDINARY["thread"]
    _ask(_serve(root, remote=False), "remember", content=text)
    with pytest.MonkeyPatch.context() as patch:
        model = Model({}, merge={"# Larkspur Press": "It moved."})
        assert compile_store(root, model, patch, batch=batch) == 0
    assert "It moved." in text_of(root, COMPANY_PAGE)
    (row,) = (root / "wiki" / "_drops.jsonl").read_text().splitlines()
    assert "not clearly one of the addresses" in json.loads(row)["reason"]


@pytest.mark.parametrize("name", REQUESTS)
def test_a_request_stands_near_an_address(name: str) -> None:
    """Each wording, by the detector a run asks; whole runs of some of them are below."""
    request = find_do_not_email_request(REQUESTS[name])
    assert request is not None and request.near and len(request.addresses) == 2


#: Runs of the shapes that saving and reading a note could change: a message with its header, a
#: list, a heading, a blank line between the request and the addresses, a typographic apostrophe.
#: A writer who speaks of themself twice: for a remote one their address is not looked up.
_ASKED = ["by the writer", "by the writer", "list", "heading", "above", "opted out", "curly"]


@once_each(
    text=[pytest.param(REQUESTS[name], id=name) for name in _ASKED], remote=OWNER_AND_REMOTE
)
def test_a_request_is_asked_about(tmp_path: Path, text: str, remote: bool) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, text, remote=remote)
    (item,) = _listed(root)
    assert "2 email addresses" in item["payload"]["question"]


@TRANSPORTS
def test_nobody_is_asked_about_a_page_that_is_marked(tmp_path: Path, batch: bool) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, f"Do not email {V}.", batch=batch)
    (item,) = _listed(root)
    _answer(root, item, "keep it")
    _ingest(root)
    _compile(root, f"Reminder: do not email {V}.", batch=batch)
    assert _listed(root) == []
    assert "is marked already" in (root / "wiki" / "_drops.jsonl").read_text()
    _compile(root, BOTH, batch=batch)  # the page of the other one is not
    assert len(_listed(root)) == 1


@pytest.mark.parametrize("text", [BOTH, f"Do not email {V}."], ids=["several", "one"])
def test_equal_notes_of_the_owner_are_one_question(tmp_path: Path, text: str) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, *[text] * 3)
    (item,) = _listed(root)
    assert item["asked_by_notes"] == 3
    _answer(root, item, "Ada Quill", shown_fingerprint=item["fingerprint"])
    _ingest(root)
    assert _marked(root) == [PERSON_PAGE] and _listed(root) == []


def test_a_remote_caller_is_not_told_of_the_owners_question(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, BOTH, f"Do not email {V}.")
    assert len(_listed(root)) == 2 and _listed(root, remote=True) == []
    for tool in ("list_pending_questions", "queue_digest"):
        assert "not to be emailed" not in _ask(_serve(root), tool)


@TRANSPORTS
def test_a_request_inside_an_answer_is_asked_about(tmp_path: Path, batch: bool) -> None:
    root = _store(tmp_path / "store", V)
    _ask(_serve(root, remote=False), "remember", content=f"{BO} likes tea.")
    with pytest.MonkeyPatch.context() as patch:
        assert compile_store(root, _Reader([{"name": BO}], {}, "likes tea"), patch) == 0
    (item,) = _listed(root)
    _answer(root, item, f"That is Cal Rook. Do not email {BO} or {V}.")
    _ingest(root)
    _compile(root, batch=batch)
    (asked,) = _listed(root)
    assert "2 email addresses" in asked["payload"]["question"]
    _answer(root, asked, "Cal Rook")
    _ingest(root)
    assert _marked(root) == [THIRD_PAGE]


@WRITERS
@pytest.mark.parametrize("text", [BOTH, f"Do not email {V}."], ids=["several", "one"])
def test_a_long_note_keeps_its_request(tmp_path: Path, remote: bool, text: str) -> None:
    root = _store(tmp_path / "store", V)
    long = _note("Filler words here. " * 1500 + text, observed_at="2024-04-10")
    _compile(root, long, remote=remote)
    (item,) = _listed(root)
    assert "Do not email" in text_of(root, "_pending_questions.md")
    _answer(root, item, "Ada Quill")
    _ingest(root)
    meta, _ = parse_frontmatter(text_of(root, PERSON_PAGE))
    assert str(meta["do_not_email_date"]) == "2024-04-10"
    assert "Filler" not in meta["do_not_email_reason"]


@pytest.mark.parametrize("remote", [False, True])
def test_the_reason_is_the_sentence_of_the_request(tmp_path: Path, remote: bool) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, f"Hers: gout. Do not email {V} (also {V.title()}).", remote=remote)
    (item,) = _listed(root)
    _answer(root, item, "keep it")
    _ingest(root)
    meta, _ = parse_frontmatter(text_of(root, PERSON_PAGE))
    assert meta["do_not_email_reason"] == "Do not email the address (also the address)."


NO_UID = "---\ntype: person\nname: {}\n---\n\nBody.\n"
NOT_VALID = "---\nuid: aaaa0006\ntype: person\nname: {}\nfield_sources: 5\n---\n\nBody.\n"


@pytest.mark.parametrize("text", [NO_UID, NOT_VALID], ids=["no uid", "not valid"])
@pytest.mark.parametrize("several", [True, False], ids=["several", "one"])
def test_a_page_that_cannot_be_marked_holds_its_question_alone(
    tmp_path: Path, text: str, several: bool
) -> None:
    root = _store(tmp_path / "store", V)
    (root / "wiki" / "zed.md").write_text(text.format("Zed Yarrow"), encoding="utf-8")
    other = f"Do not email {OTHER_EMAIL} or {BO}."
    _compile(root, INSTEAD if several else f"Do not email {BO}.", other, remote=True)
    items = _listed(root)
    queue = text_of(root, "_pending_questions.md")
    assert len(items) == 2 and queue.count("## [") == 2
    (bad,) = [i for i in items if _mentions(root, i, "Ada Quill" if several else None)]
    (good,) = [i for i in items if i["id"] != bad["id"]]
    _answer(root, bad, "Ada Quill\nZed Yarrow" if several else "Zed Yarrow")
    _answer(root, good, "Cal Rook")
    for _ in range(2):
        assert main(["ingest-answers", "--path", str(root)]) in (0, None)
    assert _marked(root) == [THIRD_PAGE]
    assert "zed.md" in text_of(root, "_pending_questions.md")
    assert [i["id"] for i in _listed(root)] == [bad["id"]]
    assert text_of(root, "zed.md") == text.format("Zed Yarrow")


def _mentions(root: Path, item: dict[str, Any], name: str | None) -> bool:
    """Whether *item* is the question whose note has *name*; ``None``: about one address."""
    if name is None:
        return "email addresses" not in item["payload"]["question"]
    block = text_of(root, "_pending_questions.md").split("\n## [")
    source = item["payload"]["source"]
    return any(source in part and name in part for part in block)


def test_a_namesake_without_a_uid_or_retired_is_told_apart(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", V)
    (root / "wiki" / "ada-quill.md").write_text(NO_UID.format("Ada Quill"), encoding="utf-8")
    gone = page("aaaa0007", "person", "Ada Quill")
    gone = gone.replace("type: person", "type: person\nstatus: retired")
    (root / "wiki" / "aaaa0007-ada.md").write_text(gone, encoding="utf-8")
    old = page("aaaa0008", "person", "Ada Quill")
    old = old.replace("type: person", "type: person\nsuperseded_by: ada-quill")
    (root / "wiki" / "aaaa0008-ada.md").write_text(old, encoding="utf-8")
    _compile(root, INSTEAD)
    (item,) = [i for i in _listed(root) if "not to be emailed" in str(i["payload"])]
    _answer(root, item, "Ada Quill")
    _ingest(root)
    held = text_of(root, "_pending_questions.md")
    assert "the page ada-quill.md, which has no uid" in held
    assert f"{PERSON_UID}, aaaa0007 (retired or merged), aaaa0008 (superseded)" in held
    assert _marked(root) == []


def test_no_page_is_marked_when_one_of_them_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: Path, *_args: Any, **_options: Any) -> None:
        if path.name == THIRD_PAGE:
            raise ReadOnlySurfaceError("read-only surface")

    root = _store(tmp_path / "store", V)
    _compile(root, INSTEAD)
    (item,) = _listed(root)
    _answer(root, item, "Ada Quill\nCal Rook")
    monkeypatch.setattr(tier0_marks, "require_writable_path", refuse)
    _ingest(root)
    assert _marked(root) == [] and len(_listed(root)) == 1


@WRITERS
@pytest.mark.parametrize(
    ("text", "asked"),
    [
        (BOTH, "2 email"),
        (INSTEAD, "2 email"),
        (f"Cal Rook likes marmalade. His desk has {V} and {BO}.", ""),
    ],
    ids=["two", "instead", "no request"],
)
def test_a_note_that_names_its_page_by_uid_asks_the_same_live_and_in_batch(
    tmp_path: Path, remote: bool, text: str, asked: str
) -> None:
    """athenaeum#4589: a live run went straight to the page and asked nothing."""
    questions = {}
    for batch in (False, True):
        root = _store(tmp_path / f"batch-{batch}", V)
        _compile(root, _note(text, uid=THIRD_UID), batch=batch, remote=remote)
        questions[batch] = [item["payload"]["question"] for item in _listed(root)]
        assert _marked(root) == []
    assert questions[False] == questions[True]
    assert len(questions[False]) == (1 if asked else 0)
    assert all(asked in question for question in questions[False])


@TRANSPORTS
def test_a_request_about_one_address_still_marks_the_page_of_the_uid(
    tmp_path: Path, batch: bool
) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, _note(f"Do not email {BO}.", uid=THIRD_UID), batch=batch)
    assert _marked(root) == [THIRD_PAGE] and _listed(root) == []


def test_the_update_of_the_page_is_made_beside_the_question(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", V)
    _ask(_serve(root, remote=False), "remember", content=_note(BOTH, uid=THIRD_UID))
    with pytest.MonkeyPatch.context() as patch:
        model = _Reader([], {"# Cal": "Likes marmalade."}, "ot email")
        assert compile_store(root, model, patch) == 0
    assert text_of(root, THIRD_PAGE).count("Likes marmalade.") == 1
    assert len(_listed(root)) == 1
    assert list((root / "raw").rglob("*.md")) == []
