# SPDX-License-Identifier: Apache-2.0
"""A request not to be emailed beside the address of somebody else (athenaeum#4589).

Every person, organisation and address is invented.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum.pii import detect_do_not_email_fact, find_do_not_email_request
from tests.privacy_support import MAPPED, PERSON_PAGE, PERSON_UID, text_of
from tests.test_do_not_email_several_4553 import TRANSPORTS, _add, _compile, _ingest, _is_marked
from tests.test_note_rights import THIRD_PAGE, V, _answer, _ask, _listed, _serve, _store

BO = "bo.lark@far.example.com"
BO_UID = "aaaa0006"
INSTEAD = f"Do not email Ada Quill, write to {BO} instead."


def _with_bo(tmp_path: Path) -> tuple[Path, str]:
    """A store with Ada Quill, and with Bo Lark whose page has his address as an alias."""
    root = _store(tmp_path / "store", V)
    return root, _add(root, BO_UID, "Bo Lark", BO)


ABOUT_ADA = {
    "write to": INSTEAD,
    "write to, next sentence": f"Do not email Ada Quill. Write to {BO}.",
    "use instead": f"Ada Quill asked not to be emailed. Use {BO} instead.",
    "email instead": f"Stop emailing Ada Quill, email {BO} instead.",
    "before it": f"Write to Bo Lark at {BO}, never email Ada Quill.",
    "another paragraph": f"Do not email Ada Quill.\n\nLunch is on Tuesday.\n\nWrite to {BO}.",
    "address of another": f"Do not email Ada Quill at {BO}.",
    "no page has the name": f"Do not email Zed Yarrow ({BO}).",
    "the sentence before": f"Ada Quill called. Stop emailing her: {BO}",
    "in small letters": f"do not email ada quill, {BO}",
    "the surname alone is equal": f"Do not email Ada Lark at {BO}.",
}


@TRANSPORTS
@pytest.mark.parametrize("text", ABOUT_ADA.values(), ids=list(ABOUT_ADA))
def test_neither_is_marked_and_the_owner_is_asked_about_both(
    tmp_path: Path, text: str, batch: bool
) -> None:
    root, bo = _with_bo(tmp_path)
    _compile(root, text, batch=batch)
    assert not _is_marked(root, PERSON_PAGE) and not _is_marked(root, bo)
    (item,) = _listed(root)
    question = item["payload"]["question"]
    assert question.startswith("Somebody asks not to be emailed.") and "keep it" not in question
    assert f"The address is a name of the page Bo Lark ({BO_UID})." in question
    assert item["priority"]["score"] == 1.0
    shown = _ask(_serve(root, remote=False), "list_pending_decisions", include_sensitive=True)
    who = "zed yarrow" if "Zed" in text else "ada lark" if "Ada Lark" in text else "ada quill"
    assert who in shown.lower() and BO in shown
    assert BO not in text_of(root, "_pending_questions.md")


@pytest.mark.parametrize("bo_is_marked", [False, True])
@TRANSPORTS
def test_the_answer_marks_the_page_it_names(
    tmp_path: Path, batch: bool, bo_is_marked: bool
) -> None:
    root, bo = _with_bo(tmp_path)
    if bo_is_marked:  # says nothing about Ada Quill
        page = root / "wiki" / bo
        page.write_text(page.read_text().replace("uid:", "do_not_email: true\nuid:", 1))
    _compile(root, INSTEAD, batch=batch)
    (item,) = _listed(root)
    _answer(root, item, "keep it")
    _ingest(root)
    assert not _is_marked(root, PERSON_PAGE) and _is_marked(root, bo) is bo_is_marked
    queue = root / "wiki" / "_pending_questions.md"
    queue.write_text(queue.read_text().replace("\nkeep it\n", "\nAda Quill\n"))
    _ingest(root)
    assert _is_marked(root, PERSON_PAGE) and _is_marked(root, bo) is bo_is_marked
    assert "several addresses" not in text_of(root, PERSON_PAGE)
    assert _listed(root) == []


@TRANSPORTS
def test_a_remote_writers_note_is_the_same_question(tmp_path: Path, batch: bool) -> None:
    root, bo = _with_bo(tmp_path)
    _compile(root, f"Do not email Cal Rook, write to {V} instead.", batch=batch, remote=True)
    (item,) = _listed(root)
    assert "keep it" not in item["payload"]["question"]
    assert item["address_belongs_to"] == f"Ada Quill ({PERSON_UID})"
    assert "Bo Lark" not in item["payload"]["question"]
    assert _listed(root, remote=True) == []
    assert not _is_marked(root, PERSON_PAGE) and not _is_marked(root, bo)


@TRANSPORTS
def test_an_address_in_a_contact_record_is_shown_with_its_person(
    tmp_path: Path, batch: bool
) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, f"Do not email Cal Rook, write to {V} instead.", batch=batch)
    (item,) = _listed(root)
    assert item["address_belongs_to"] == f"Ada Quill ({PERSON_UID})"
    assert not _is_marked(root, PERSON_PAGE) and not _is_marked(root, THIRD_PAGE)


def test_a_page_in_a_private_place_is_not_named(tmp_path: Path) -> None:
    root, _ = _with_bo(tmp_path)
    rule = {"name": "own", "select": {"page_type": "person"}, "to": {"store": "vault"}}
    (root / "athenaeum.yaml").write_text(json.dumps({**MAPPED, "privacy": {"rules": [rule]}}))
    _compile(root, INSTEAD)
    pages = [p for p in root.rglob("*.md") if "raw" not in p.relative_to(root).parts]
    assert any("Bo Lark" in p.read_text() for p in pages)
    assert not any("do_not_email: true" in p.read_text() for p in pages)
    queue = text_of(root, "_pending_questions.md")
    assert "Somebody asks not to be emailed." in queue
    assert "Bo Lark" not in queue and BO_UID not in queue


ABOUT_BO = {
    "address": f"Do not email {BO}.",
    "name and address": f"Do not email Bo Lark at {BO}.",
    "surname": f"Please do not email Mr. Lark ({BO}).",
    "first name": f"Bo ({BO}) asked us to stop emailing him.",
    "initial": f"B. Lark asked not to be emailed. His address is {BO}.",
    "with a company": f"Bo Lark of Larkspur Press opted out: {BO}",
    "stop": f"Stop emailing {BO}.",
    "never": f"Never email {BO} again.",
    "we never": f"We will never email {BO} again.",
    "another way": f"Do not email {BO}, call instead.",
    "instead of": f"Do not email {BO} instead of calling.",
    "or write to": f"Do not email or write to {BO}.",
    "a month": f"In March {BO} asked to unsubscribe.",
    "an abbreviation": f"Under GDPR we must not email {BO}.",
}


@pytest.mark.parametrize("text", ABOUT_BO.values(), ids=list(ABOUT_BO))
def test_a_request_about_the_person_of_the_address_is_applied(tmp_path: Path, text: str) -> None:
    root, bo = _with_bo(tmp_path)
    _compile(root, text)
    assert _is_marked(root, bo) and not _is_marked(root, PERSON_PAGE)
    assert _listed(root) == []


@TRANSPORTS
@pytest.mark.parametrize(
    ("uid", "text", "marked"),
    [
        (PERSON_UID, INSTEAD, True),
        (PERSON_UID, f"Do not email her, write to {BO} instead.", True),
        (PERSON_UID, f"Do not email {BO}.", True),
        (BO_UID, INSTEAD, False),
        (BO_UID, f"Do not email her, write to {BO} instead.", False),
        (PERSON_UID, f"Do not email Bo Lark ({BO}).", False),
    ],
)
def test_a_note_with_a_uid(
    tmp_path: Path, uid: str, text: str, marked: bool, batch: bool
) -> None:
    """The page of the ``uid`` is marked, unless the request names somebody else."""
    root, bo = _with_bo(tmp_path)
    _compile(root, f"---\nuid: {uid}\n---\n{text}", batch=batch)
    assert _is_marked(root, PERSON_PAGE) is marked and not _is_marked(root, bo)
    asked = [i for i in _listed(root) if "not to be emailed" in i["payload"]["question"]]
    assert len(asked) == (0 if marked else 1)


@TRANSPORTS
def test_of_two_addresses_the_one_to_write_to_need_not_be_marked(
    tmp_path: Path, batch: bool
) -> None:
    root, bo = _with_bo(tmp_path)
    page = root / "wiki" / PERSON_PAGE
    text = f"Do not email {V}, write to {BO} instead."
    _compile(root, text, batch=batch)
    assert len(_listed(root)) == 1 and not _is_marked(root, bo)
    _answer(root, _listed(root)[0], "Ada Quill")
    _ingest(root)
    assert "do_not_email: true" in page.read_text()
    _compile(root, text + " Again.", batch=batch)
    assert _listed(root) == []


@pytest.mark.parametrize(
    "text",
    [
        f"Don't stop emailing {BO}.",
        f"Don\u2019t stop emailing {BO}.",
        f"Never stop emailing {BO}.",
        f"We never email passwords. Questions: {BO}",
        f"They stop emailing after a week. {BO}",
    ],
)
def test_what_is_no_request(text: str) -> None:
    assert find_do_not_email_request(text) is None


def test_who_is_named_and_where_to_write() -> None:
    request = find_do_not_email_request(f"Dr. Ada Quill's office: do not email her. Use {BO}.")
    assert request is not None
    assert (request.names, request.instead, request.about) == (("Ada Quill",), (BO,), ())
    assert detect_do_not_email_fact(INSTEAD) is None
    request = find_do_not_email_request(f"Do not email {V}, write to Cal Rook at {BO} instead.")
    assert request is not None and request.about == (V,)
    # Given once as the one to write to, and once as the one that is not to be emailed.
    request = find_do_not_email_request(f"Write to {BO}. No, do not email {BO}.")
    assert request is not None and request.instead == ()


def test_the_drop_log_has_a_note_that_names_nobody(tmp_path: Path) -> None:
    root, bo = _with_bo(tmp_path)
    _compile(root, f"We removed customers who opted out. Contact {BO}.")
    assert _listed(root) == [] and not _is_marked(root, bo)
    rows = [json.loads(r) for r in (root / "wiki" / "_drops.jsonl").read_text().splitlines()]
    assert any("not clearly" in str(row) for row in rows)


HEADER = f"From: {V}\n\n"
NOT_A_PERSON = {
    "passwords": HEADER + "Reminder: don't email passwords to anybody.",
    "contracts": HEADER + "Please never email the signed contracts.",
    "notes to somebody": HEADER + "Do not email meeting notes to others.",
    "passive": HEADER + "Passwords must not be emailed.",
    "this on": HEADER + "Please do not email this to anybody.",
    "whoever": HEADER + "You get this unless you opted out.",
}


@TRANSPORTS
@pytest.mark.parametrize("text", NOT_A_PERSON.values(), ids=list(NOT_A_PERSON))
def test_what_is_not_about_a_person_marks_no_page(
    tmp_path: Path, text: str, batch: bool
) -> None:
    """athenaeum#4595: with a ``uid`` in the note the page was marked."""
    root, _ = _with_bo(tmp_path)
    _compile(root, f"---\nuid: {PERSON_UID}\n---\n{text}", batch=batch)
    assert not _is_marked(root, PERSON_PAGE) and _listed(root) == []
    rows = [json.loads(r) for r in (root / "wiki" / "_drops.jsonl").read_text().splitlines()]
    assert sum("not clearly" in str(row) for row in rows) == 1


@TRANSPORTS
@pytest.mark.parametrize(
    "text",
    [
        "Please do not email me again.",
        "Please stop emailing her.",
        "She must not be emailed.",
        "Never email Ada Quill, she said.",
        "We say it by phone: do not email passwords. Do not email her again.",
    ],
)
def test_a_request_below_the_header_marks_the_page(
    tmp_path: Path, text: str, batch: bool
) -> None:
    root, _ = _with_bo(tmp_path)
    _compile(root, f"---\nuid: {PERSON_UID}\n---\n{HEADER}{text}", batch=batch)
    assert _is_marked(root, PERSON_PAGE) and _listed(root) == []


@TRANSPORTS
@pytest.mark.parametrize(
    "text",
    ["Please do not email the new client.", "Do not email customers.", "Never email Bo Lark."],
)
def test_who_is_meant_is_asked_when_the_words_do_not_tell(
    tmp_path: Path, text: str, batch: bool
) -> None:
    root, bo = _with_bo(tmp_path)
    _compile(root, f"---\nuid: {PERSON_UID}\n---\n{HEADER}{text}", batch=batch)
    assert not _is_marked(root, PERSON_PAGE) and not _is_marked(root, bo)
    (item,) = _listed(root)
    assert item["payload"]["question"].startswith("Somebody asks not to be emailed.")


def test_a_thing_sent_to_the_address_is_asked_about(tmp_path: Path) -> None:
    root, bo = _with_bo(tmp_path)
    _compile(root, f"Do not email passwords to {BO}.")
    assert not _is_marked(root, bo) and len(_listed(root)) == 1


@pytest.mark.parametrize(
    ("said", "of_person"),
    [
        ("Do not email passwords to anybody.", False),
        ("Do not email her invoices.", False),
        ("Do not email notes to them.", False),
        ("The contract must not be emailed.", False),
        ("Do not email her.", True),
        ("Do not email her about invoices.", True),
        ("Do not email.", True),
        ("Stop emailing.", True),
        ("Do not email any more.", True),
        ("Do not email this address.", True),
        ("He should not be contacted by email.", True),
        ("Do not contact her by email.", True),
        ("She asked to unsubscribe.", True),
        ("Do not email Ada Quill.", None),
        ("Do not email the client about invoices.", None),
        ("Do not email him from sales.", True),
        ("The client must not be emailed.", None),
    ],
)
def test_whether_a_request_is_about_a_person(said: str, of_person: bool | None) -> None:
    request = find_do_not_email_request(HEADER + said)
    assert request is not None and request.of_person is of_person
