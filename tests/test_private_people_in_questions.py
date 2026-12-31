# SPDX-License-Identifier: Apache-2.0
"""A question and the log name nobody whose page is kept private.

Every person, organisation and address here is invented."""

from __future__ import annotations

import copy
import json
import logging
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import intake_destination, questions_aside
from athenaeum.answers import parse_pending_questions, resolve_by_id
from athenaeum.cli import main
from athenaeum.models import EscalationItem, parse_frontmatter
from athenaeum.storage import AccessDenied, PrivateStoreAway, load_config
from athenaeum.tiers import left_out_escalations, tier4_escalate
from tests import test_suspect_records_4517 as suspects
from tests.privacy_support import (
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    Model,
    compile_store,
    note,
    opened,
    page,
    seed,
)
from tests.test_page_rules import labelled, move
from tests.test_routed_type_pages import DEFAULT_CLASSIFY_MODEL, Counting
from tests.test_routed_type_pages import Reads as ReadsNeo

JOE = suspects.JOE_UID


class Reads(ReadsNeo):
    """Reads one new page, of *who*, in every note."""

    def __init__(self, kind: str, who: str = "Neo Newcomer") -> None:
        super().__init__(kind)
        self.who = who

    def respond(self, params: dict[str, Any]) -> str:
        return super().respond(params).replace("Neo Newcomer", self.who)


KEPT = {
    "label": {"label": "personal"},
    "type": {"page_type": "person"},
    "reference": {"page_type": "reference"},
}
BATCH = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])


def _config(kept_by: str) -> dict[str, Any]:
    """Contact details are always private; whole people by a rule, a route, or not."""
    config = copy.deepcopy(MAPPED)
    config["librarian"] = {"attribution": {"escalate": True, "mode": "enforce"}}
    if kept_by in KEPT:
        rule = {"name": "own", "select": KEPT[kept_by], "to": {"store": "vault"}}
        config["privacy"] = {"rules": [rule]}
    elif kept_by == "route":
        config["storage"]["routes"].append({"page_type": "person", "to": ["vault"]})
    return config


def _write(root: Path, kept_by: str) -> None:
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(_config(kept_by)), encoding="utf-8")


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any) -> Path:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    caplog.set_level(logging.DEBUG)
    pages = {
        PERSON_PAGE: labelled(body="Hello."),
        f"{JOE}-joe-brown.md": page(JOE, "company", "Joe Brown"),
    }
    return seed(tmp_path / "k", _config("nothing"), pages=pages)


def _queue(root: Path) -> str:
    path = root / "wiki" / "_pending_questions.md"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _nobody(root: Path, caplog: Any, *names: str) -> None:
    """None of *names* is in a public file other than the page itself, or in the log."""
    for path in (root / "wiki").rglob("*"):
        if path.is_file() and path.name != PERSON_PAGE:
            text = path.read_text(encoding="utf-8")
            assert not [name for name in names if name in text], path
    said = "\n".join(record.getMessage() for record in caplog.records)
    assert not [name for name in names if name in said]


@BATCH
@pytest.mark.parametrize("kept_by", ["label", "type", "route"])
@pytest.mark.parametrize("private_is", ["the person", "another holder"])
def test_nothing_is_asked_about_a_suspect_of_a_private_page(
    root: Path, monkeypatch: Any, caplog: Any, kept_by: str, private_is: str, batch: bool
) -> None:
    with opened(root) as store:
        if private_is == "the person":
            suspects.park(store, root, shadow=False)
        else:
            monkeypatch.setattr(suspects, "JOE_UID", PERSON_UID)
            suspects.park(store, root, uid=JOE, shadow=False)
    _write(root, kept_by)
    caplog.clear()
    for _ in range(2):  # before the page has moved, and after it
        assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    _nobody(root, caplog, "Ada Quill", PERSON_UID)
    assert "1 suspect(s) are about a private page" in caplog.text
    # The owner still finds it.
    (path,) = root.rglob("_attribution/suspects/*.md")
    assert main(["attribution", "show", path.stem, "--path", str(root)]) == 0


@BATCH
def test_a_suspect_of_a_public_page_is_asked_about(
    root: Path, monkeypatch: Any, batch: bool
) -> None:
    with opened(root) as store:
        suspects.park(store, root, shadow=False)
    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    assert "Ada Quill" in _queue(root) and "attribution-suspect:" in _queue(root)


def test_a_question_that_waits_goes_with_the_page(root: Path, monkeypatch: Any) -> None:
    with opened(root) as store:
        suspects.park(store, root, shadow=False)
    compile_store(root, Model({}), monkeypatch)
    assert "Ada Quill" in _queue(root)
    _write(root, "label")
    assert move(root).questions == 1
    assert "Ada Quill" not in _queue(root) and PERSON_UID not in _queue(root)
    aside = root / "vault" / "whole-pages" / "_questions.md"
    assert "attribution-suspect:" in aside.read_text(encoding="utf-8")


def _from(address: str, name: str) -> str:
    return (
        "---\nobserved_at: 2026-09-30T11:04:00Z\n"
        f"correspondent_email: {address}\ncorrespondent_name: {name}\n---\n\nAbout the boat.\n"
    )


@pytest.mark.parametrize("kept_by", ["type", "route"])
@pytest.mark.parametrize("case", ["recorded", "another name", "held by another", "withheld"])
def test_the_address_of_a_sender_whose_page_is_private(
    root: Path, monkeypatch: Any, caplog: Any, kept_by: str, case: str
) -> None:
    """Only a live run records the address of a sender."""
    config = _config(kept_by)
    if case != "withheld":
        config["librarian"]["attribution"]["mode"] = "observe"
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    if case == "held by another":
        (root / "vault").mkdir(exist_ok=True)
        held = f"---\nuid: {JOE}\npii: true\nemails: [neo@fern.example.com]\n---\n"
        (root / "vault" / "joe.md").write_text(held, encoding="utf-8")
        (root / "wiki" / f"{JOE}-joe-brown.md").unlink()
    name = "Bo Ash" if case == "another name" else "Neo Newcomer"
    address = "joe.brown@fern.example.com" if case == "withheld" else "neo@fern.example.com"
    note(root, 0, _from(address, name))
    assert compile_store(root, Reads("person"), monkeypatch) == 0
    texts = [path.read_text(encoding="utf-8") for path in (root / "vault").rglob("*.md")]
    (uid,) = (parse_frontmatter(text)[0]["uid"] for text in texts if "# Neo Newcomer" in text)
    _nobody(root, caplog, "Neo Newcomer", uid)
    if case == "recorded":
        assert "Recorded correspondent address for a private page" in caplog.text
    elif case != "withheld":
        _the_owner_can_close_it(root, "clearly" if case == "another name" else "somebody else", uid)


def _the_owner_can_close_it(root: Path, why: str, uid: str) -> None:
    (question,) = parse_pending_questions(root / "wiki" / "_pending_questions.md")
    assert question.entity == "a private page"
    text = " ".join(question.raw_block.split())
    assert "n***@fern.example.com" in text and why in text and "20240410" not in text
    # The full one is in the private store, under the id that the public one gives.
    key = question.source.removeprefix("private-question:")
    full = (root / "vault" / "whole-pages" / "_questions.md").read_text(encoding="utf-8")
    assert f"The public question is {key}." in full and f"under {key}" in text
    assert "Neo Newcomer" in full and uid in full and "sessions/20240410" in full

    queue = root / "wiki" / "_pending_questions.md"
    before = sorted((root / "raw").rglob("*.md"))
    assert resolve_by_id(queue, question.id, "dismiss")["ok"]
    assert main(["ingest-answers", "--path", str(root)]) == 0
    held = _queue(root)
    if "**Write-back**: held" in held:  # its source is no file: the owner says that is fine
        queue.write_text(held.replace("**Write-back**: held", "**Write-back**: waived"), "utf-8")
        assert main(["ingest-answers", "--path", str(root)]) == 0
    assert "a private page" not in _queue(root)
    made = [path for path in (root / "raw").rglob("*.md") if path not in before]
    assert not [path for path in made if "Neo" in path.read_text(encoding="utf-8")], made


def _note(root: Path, text: str) -> Path:
    note(root, 0, text)
    return root / "raw" / "sessions" / "20240410T120000Z-aabbccd0.md"


def test_nobody_is_named_when_the_full_question_cannot_be_kept(
    root: Path, monkeypatch: Any, caplog: Any
) -> None:
    def fail(*_: Any) -> None:
        raise OSError("not connected")

    _write(root, "type")
    monkeypatch.setattr(questions_aside, "keep_questions", fail)
    path = _note(root, _from("neo@fern.example.com", "Bo Ash"))
    path.rename(path.with_name("Neo Newcomer visit.md"))
    compile_store(root, Reads("person"), monkeypatch)
    assert "could not be written" in _queue(root)
    caplog.clear()  # the log on the owner's machine names the file of a note
    _nobody(root, caplog, "Neo Newcomer")


@BATCH
def test_the_file_name_of_a_private_note_is_not_shown(
    root: Path, monkeypatch: Any, batch: bool
) -> None:
    """It says its type, and the model's answer about it is cut off."""
    _write(root, "route")
    path = _note(root, "---\ntype: person\nname: Neo Newcomer\n---\n\nAbout the boat.\n")
    path.rename(path.with_name("Neo Newcomer visit.md"))
    with opened(root) as store:
        item = EscalationItem("sessions/Neo Newcomer visit.md", "Neo Newcomer", "principled", "x")
        tier4_escalate([item], root / "wiki" / "_pending_questions.md", store=store)
    assert "Neo" not in _queue(root) and "a private page" in _queue(root)
    full = (root / "vault" / "whole-pages" / "_questions.md").read_text(encoding="utf-8")
    assert "Neo Newcomer visit.md" in full


class Writes(Counting):
    """Reads every note as one about *who*, and adds a line to that page."""

    def __init__(self, who: str) -> None:
        super().__init__({})
        self.who = who

    def respond(self, params: dict[str, Any]) -> str:
        said = params["messages"][0]["content"]
        if "## Existing page content" in said:
            return json.dumps({"ops": [{"op": "append_section", "text": "Sails."}]})
        if params["model"] == DEFAULT_CLASSIFY_MODEL and "## Person hints" not in said:
            found = {"name": self.who, "entity_type": "person", "tags": [], "access": "internal",
                     "observations": "Sails."}  # fmt: skip
            return json.dumps([found])
        return super().respond(params)


@BATCH
@pytest.mark.parametrize("private_is", ["the sender", "the other page"])
def test_a_refused_update_about_a_page_that_moves_in_the_same_run(
    root: Path, monkeypatch: Any, caplog: Any, private_is: str, batch: bool
) -> None:
    (root / "wiki" / f"{JOE}-joe-brown.md").write_text(page(JOE, "person", "Joe Brown"), "utf-8")
    sender, other = (PERSON_UID, "Joe Brown") if private_is == "the sender" else (JOE, "Ada Quill")
    (root / "vault").mkdir(exist_ok=True)
    held = f"---\nuid: {sender}\npii: true\nemails: [fern@fern.example.com]\n---\n"
    (root / "vault" / "rec.md").write_text(held, encoding="utf-8")
    note(root, 0, "---\ncorrespondent_email: fern@fern.example.com\n---\n\nAbout sails.\n")
    _write(root, "label")
    assert compile_store(root, Writes(other), monkeypatch, batch=batch) == 0
    assert not (root / "wiki" / PERSON_PAGE).exists()
    aside = (root / "vault" / "whole-pages" / "_questions.md").read_text(encoding="utf-8")
    assert "Refused 1 update(s)" in aside
    assert PERSON_UID not in _queue(root) and "Ada Quill" not in _queue(root)


class Raises(Counting):
    """Reads *found* in the note, and asks about the page of Joe Brown when *asks*."""

    def __init__(self, *found: tuple[str, str], asks: bool = False) -> None:
        super().__init__({})
        self.found, self.asks = found, asks

    def respond(self, params: dict[str, Any]) -> str:
        said = params["messages"][0]["content"]
        if "## Existing page content" in said and self.asks:
            return (
                "ESCALATE: the page and the note differ on what Neo Newcomer sold.\n"
                'PAGE: "old"\nNEW: "Neo Newcomer sold the boat"\n---\n# x\n'
            )
        if "## Existing page content" in said:
            return json.dumps({"ops": [{"op": "append_section", "text": "Sails."}]})
        if "## Entity to create" in said:
            return "# Neo Newcomer\n\nSails.\n"
        if params["model"] == DEFAULT_CLASSIFY_MODEL and "## Person hints" not in said:
            each = {"tags": [], "access": "internal", "observations": "Sails."}
            return json.dumps([{"name": n, "entity_type": t, **each} for n, t in self.found])
        return super().respond(params)


NEO = ("Neo Newcomer", "person")
FIRM = ("Joe Brown", "company")
SAID = "Joe Brown and Neo Newcomer sold the boat."
QUOTING = {
    "the merge asks": (Raises(FIRM, NEO, asks=True), SAID, "differ on what"),
    "a long note": (
        Raises(FIRM, NEO),
        "\n\n".join(f"Paragraph {n}: {SAID} " + "Again. " * 40 for n in range(700)),
        "long note",
    ),
    "a refused update": (
        Raises(("Bo Ash", "person"), ("Neo Newcomer", "reference")),
        "Neo Newcomer sold the boat.",
        "Refused 1 update(s)",
    ),
    "a name not used": (Raises(("ready", "concept"), NEO), SAID, "was suppressed"),
    "an unknown address": (
        Raises(("bo@moss.example.com", "company"), NEO),
        SAID,
        "no known entity",
    ),
}


@BATCH
@pytest.mark.parametrize("kept_by", ["type", "route"])
@pytest.mark.parametrize("case", QUOTING)
def test_no_public_question_quotes_a_note_that_made_a_private_page(
    root: Path, monkeypatch: Any, kept_by: str, case: str, batch: bool
) -> None:
    model, text, asked = QUOTING[case]
    (root / "wiki" / PERSON_PAGE).unlink()
    if case == "a refused update":
        # People are public here. Joe sent the note, and the model writes to Bo.
        kept_by = "reference"
        (root / "wiki" / f"{JOE}-joe-brown.md").write_text(page(JOE, "person", "Joe Brown"))
        (root / "wiki" / "aaaa0009-bo-ash.md").write_text(page("aaaa0009", "person", "Bo Ash"))
        (root / "vault").mkdir()
        held = f"---\nuid: {JOE}\npii: true\nemails: [joe@fern.example.com]\n---\n"
        (root / "vault" / "rec.md").write_text(held, encoding="utf-8")
        text = f"---\ncorrespondent_email: joe@fern.example.com\n---\n\n{text}\n"
    _write(root, kept_by)
    note(root, 0, text)
    compile_store(root, model, monkeypatch, batch=batch)
    files = [p for p in (root / "wiki").rglob("*") if p.is_file() and p.name.startswith("_pending")]
    assert not [p for p in files if "Newcomer" in p.read_text(encoding="utf-8")]
    assert "a private page" in _queue(root)
    aside = (root / "vault" / "whole-pages" / "_questions.md").read_text(encoding="utf-8")
    assert asked in aside and "Newcomer" in aside
    key = parse_pending_questions(root / "wiki" / "_pending_questions.md")[0].source
    assert f"The public question is {key.removeprefix('private-question:')}." in aside


@BATCH
def test_a_note_without_a_private_page_is_asked_about_as_before(
    root: Path, monkeypatch: Any, batch: bool
) -> None:
    model, text, asked = QUOTING["the merge asks"]
    note(root, 0, text)
    compile_store(root, model, monkeypatch, batch=batch)
    assert asked in _queue(root) and "a private page" not in _queue(root)


@BATCH
def test_the_store_goes_away_while_a_note_is_compiled(
    root: Path, monkeypatch: Any, batch: bool
) -> None:
    def away(*_: Any) -> None:
        raise PrivateStoreAway("gone")

    model, text, _asked = QUOTING["the merge asks"]
    _write(root, "type")
    (root / "wiki" / PERSON_PAGE).unlink()
    note(root, 0, text)
    monkeypatch.setattr(questions_aside, "require_whole_page_place", away)
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert "could not be written" in _queue(root) and "Newcomer" not in _queue(root)


@pytest.mark.parametrize("private_is", ["source", "target"])
def test_an_open_proposal_goes_with_the_page(root: Path, private_is: str) -> None:
    pages = [f"{JOE}-joe-brown.md", PERSON_PAGE]
    into, source = pages if private_is == "source" else reversed(pages)
    argv = ["decisions", "propose-fold", "--into", into, "--source", source, "--rationale", "one"]
    assert main([*argv, "--apply", "--path", str(root)]) == 0
    _write(root, "label")
    assert move(root).questions >= 1
    left = (root / "wiki" / "_pending_merges.md").read_text(encoding="utf-8")
    assert PERSON_UID not in left and "ada-quill" not in left and "Ada Quill" not in left


def test_a_name_inside_another_name_moves_no_question(root: Path, monkeypatch: Any) -> None:
    (root / "wiki" / PERSON_PAGE).write_text(
        labelled(body="Hello.").replace("name: Ada Quill\n", "name: Ada Quill\naliases: [Ed]\n"),
        encoding="utf-8",
    )
    note(root, 0, _from("neo@fern.example.com", "Bo Ash"))
    compile_store(root, Reads("person", "Fred Oldcomer"), monkeypatch)
    assert "Fred Oldcomer" in _queue(root)
    _write(root, "label")
    assert move(root).questions == 0
    assert "Fred Oldcomer" in _queue(root)


@pytest.mark.parametrize("which", ["people", "unchecked"])
def test_a_question_about_a_long_note_goes_with_a_page_it_lists(root: Path, which: str) -> None:
    rest = {"Joe Brown": [(0, "First.")], "Ada Quill": [(1, "Second.")]}
    items = left_out_escalations([], {}, "sessions/a.md", **{which: rest})
    with opened(root) as store:
        tier4_escalate(items, root / "wiki" / "_pending_questions.md", store=store)
    assert "Ada Quill" in _queue(root)
    _write(root, "label")
    assert move(root).questions == 1
    assert "Ada Quill" not in _queue(root)


def test_a_name_that_a_public_page_has_too_moves_no_question(root: Path) -> None:
    """The uid of the private page does."""
    (root / "wiki" / "aaaa0009-ada.md").write_text(
        page("aaaa0009", "company", "Ada Quill"), "utf-8"
    )
    items = [
        EscalationItem("sessions/a.md", "Ada Quill", "principled", "Which year?"),
        EscalationItem("sessions/b.md", "Joe Brown", "principled", f"Is it {PERSON_UID}?"),
    ]
    with opened(root) as store:
        tier4_escalate(items, root / "wiki" / "_pending_questions.md", store=store)
    _write(root, "label")
    assert move(root).questions == 1
    assert "Which year?" in _queue(root) and PERSON_UID not in _queue(root)


def test_a_question_about_a_sender_goes_with_the_page(root: Path, monkeypatch: Any) -> None:
    """It was asked while the page was public."""
    (root / "wiki" / PERSON_PAGE).unlink()
    note(root, 0, _from("neo@fern.example.com", "Bo Ash"))
    compile_store(root, Reads("person"), monkeypatch)
    assert "Neo Newcomer" in _queue(root)
    _write(root, "type")
    assert move(root).questions == 1
    assert "Neo Newcomer" not in _queue(root)


@BATCH
@pytest.mark.parametrize("takes_text", [True, False], ids=["", "not written to either"])
def test_a_page_nobody_may_look_at_counts_as_a_private_one(
    root: Path, monkeypatch: Any, caplog: Any, takes_text: bool, batch: bool
) -> None:
    looked = []

    def refused(*_: Any) -> None:
        looked.append(1)
        raise AccessDenied("read", "vault", None)

    model, text, asked = QUOTING["an unknown address"]
    model = Raises(FIRM, *model.found)
    _write(root, "type")
    (root / "wiki" / PERSON_PAGE).unlink()
    note(root, 0, text)
    monkeypatch.setattr(intake_destination, "private_page_with", refused)
    if not takes_text:
        monkeypatch.setattr(questions_aside, "keep_questions", refused)
    for _run in range(2):
        assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert looked
    assert "a private page" in _queue(root) and "Newcomer" not in _queue(root)
    aside = root / "vault" / "whole-pages" / "_questions.md"
    if takes_text:
        assert asked in aside.read_text(encoding="utf-8")
    else:
        assert not aside.exists() and "the full question was not kept" in _queue(root)
        assert "could not be kept in its store (AccessDenied)" in caplog.text
    # The note is used up, and its text is on the public page once.
    assert not list((root / "raw").rglob("*.md"))
    firm = (root / "wiki" / f"{JOE}-joe-brown.md").read_text(encoding="utf-8")
    assert firm.count("Sails.") == 1


@BATCH
def test_the_disk_with_the_private_store_is_away_and_comes_back(
    root: Path, monkeypatch: Any, batch: bool
) -> None:
    model, text, asked = QUOTING["the merge asks"]
    settings = _config("type")
    settings["librarian"]["stuck_file_backoff_base_seconds"] = 0
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")
    (root / "wiki" / PERSON_PAGE).unlink()
    note(root, 0, "Bo Ash sails.")
    compile_store(root, Raises(("Bo Ash", "person")), monkeypatch, batch=batch)
    assert (root / "vault" / "whole-pages").is_dir() and not _queue(root)

    (root / "vault").rename(root.parent / "disk")
    item = EscalationItem("sessions/x.md", "Neo Newcomer", "ambiguous", "Neo Newcomer sold it.")
    with opened(root) as store:
        config = load_config(root)
        aside = questions_aside.without_names(store, config, "vault", item, said="Said.")
    assert "the full question was not kept" in aside.description
    assert "Newcomer" not in repr(aside) and "sessions/x.md" not in repr(aside)
    note(root, 1, text)
    compile_store(root, model, monkeypatch, batch=batch)
    assert "Newcomer" not in _queue(root)
    assert not (root / "vault" / "whole-pages").exists()  # nothing is started in its place
    assert list((root / "raw").rglob("*.md")) and not _queue(root)  # the note waits

    shutil.rmtree(root / "vault", ignore_errors=True)
    (root.parent / "disk").rename(root / "vault")
    compile_store(root, model, monkeypatch, batch=batch)
    assert "Newcomer" not in _queue(root)
    assert not list((root / "raw").rglob("*.md"))
    kept = (root / "vault" / "whole-pages" / "_questions.md").read_text(encoding="utf-8")
    assert "a private page" in _queue(root) and asked in kept


@pytest.mark.parametrize("case", ["the merge asks", "a name not used", "an unknown address"])
@BATCH
def test_a_store_without_a_private_place_asks_every_question_as_it_is(
    root: Path, monkeypatch: Any, case: str, batch: bool
) -> None:
    (root / "athenaeum.yaml").write_text("{}\n", encoding="utf-8")
    seen = []
    for module in ("batch", "compile_file"):

        def same(store: Any, config: Any, items: Any, **rest: Any) -> Any:
            out = questions_aside.for_the_public_queue(store, config, items, **rest)
            seen.append(out == list(items))
            return out

        monkeypatch.setattr(f"athenaeum.{module}.for_the_public_queue", same)
    model, text, asked = QUOTING[case]
    note(root, 0, text)
    compile_store(root, model, monkeypatch, batch=batch)
    assert seen and all(seen)
    assert asked in _queue(root) and "a private page" not in _queue(root)
