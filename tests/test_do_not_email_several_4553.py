# SPDX-License-Identifier: Apache-2.0
"""A request not to be emailed in a note that names several addresses (athenaeum#4553).

Every person, organisation and address is invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.models import parse_frontmatter
from athenaeum.pii import detect_do_not_email_fact
from tests.privacy_support import (
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    Model,
    compile_store,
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
TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
WRITERS = pytest.mark.parametrize("remote", [False, True], ids=["owner", "remote"])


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


@TRANSPORTS
@WRITERS
@pytest.mark.parametrize(
    ("text", "count"),
    [(BOTH, 2), (INSTEAD, 2), (f"Do not email {V}, {BO} or {OTHER_EMAIL}.", 3)],
)
@pytest.mark.parametrize(
    "found", [[], [{"name": V}, {"name": BO}]], ids=["nothing", "the addresses"]
)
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


@WRITERS
@pytest.mark.parametrize(
    ("says", "pages"),
    [
        ("Ada Quill", [PERSON_PAGE]),
        ("Ada Quill\nCal Rook", [PERSON_PAGE, THIRD_PAGE]),
        ("ada quill and Cal Rook.", [PERSON_PAGE, THIRD_PAGE]),
        ("Ada Quill\nAda Quill", [PERSON_PAGE]),
        ("dismiss", []),
    ],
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


def test_the_question_about_an_unknown_address_is_as_before(tmp_path: Path) -> None:
    root = _store(tmp_path / "store", V)
    _compile(root, f"Do not email {BO}.", found=[{"name": BO}])
    (item,) = _listed(root)
    assert "resolves to no known entity" in item["payload"]["question"]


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
