# SPDX-License-Identifier: Apache-2.0
"""A note that is tried again adds nothing twice (athenaeum#4562), batch and live.

A note's pages are written one after the other, and its raw file is removed last. What can
fail on the way is made to fail for three runs here, then the fourth run is left alone.
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch, compile_file, librarian, note_progress
from athenaeum.librarian import run
from athenaeum.models import EscalationItem, RawFile, TokenUsage, WikiEntity
from athenaeum.note_progress import (
    ALREADY_WRITTEN,
    NOTE_PROGRESS_NAME,
    NoteProgress,
    merge_progress,
)
from athenaeum.page_merge import merge_page
from athenaeum.person_registry import PersonRegistry
from athenaeum.questions_aside import about_pages_to_come
from athenaeum.storage import undo
from athenaeum.tiers import tier4_escalate
from tests import test_batch_deadline_4159 as deadline
from tests.test_batch_mode import (  # noqa: F401 - the fixture is used by name
    DEFAULT_CLASSIFY_MODEL,
    _clean_env,
    _FakeClient,
    _open_stores,
    _patch_uids,
    _scripted_responder,
    _seed_root,
    _store_over,
)

pytest.importorskip("anthropic")

TRANSPORTS = ("batch", "live")
NOTE = "Acme Corp sails. WidgetOne too, bo@moss.example.com too.\n"


class Killed(BaseException):
    """Stands for a process that ends: nothing in the package catches it."""


def _fail(*_args: Any, **_kwargs: Any) -> Any:
    raise OSError("injected")


def _kill(*_args: Any, **_kwargs: Any) -> Any:
    raise Killed


class Corpus:
    """One page, one note that adds to it, makes another and raises a question."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
        self.monkeypatch = monkeypatch
        self.transport = transport
        self.root = _seed_root(tmp_path, "root", [NOTE], with_acme=True)
        (self.root / "athenaeum.yaml").write_text(
            "librarian:\n  stuck_file_threshold: 99\n  stuck_file_backoff_base_seconds: 0\n"
        )
        self.page = self.root / "wiki" / "acme1234-acme-corp.md"
        self.queue = self.root / "wiki" / "_pending_questions.md"
        _clean_env(monkeypatch)
        _patch_uids(monkeypatch)
        monkeypatch.setattr(librarian, "NAME_MODEL_WAITS", 0)
        client = _FakeClient(self._say, allow_sync=True)
        monkeypatch.setattr("anthropic.Anthropic", lambda **_kwargs: client)

    @staticmethod
    def _say(params: dict[str, Any]) -> str:
        if params["model"] != DEFAULT_CLASSIFY_MODEL:
            return _scripted_responder(params)
        said = {"tags": [], "access": "internal", "observations": "Sails."}
        return json.dumps(
            [
                {"name": "WidgetOne", "entity_type": "concept", **said},
                {"name": "bo@moss.example.com", "entity_type": "company", **said},
            ]
        )

    @property
    def target(self) -> Any:
        return batch if self.transport == "batch" else compile_file

    @property
    def record(self) -> Path:
        return self.root / "wiki" / NOTE_PROGRESS_NAME

    def drops(self) -> str:
        ledger = self.root / "wiki" / "_drops.jsonl"
        return ledger.read_text() if ledger.exists() else ""

    def all_once(self) -> None:
        """The note is used up, and everything of it is there one time."""
        assert self.times_on_page() == 1
        [made] = self.new_pages()
        body = made.read_text().split("---\n", 2)[2]
        assert body.count("Facts about WidgetOne.") == 1
        assert "Merged note from" not in made.read_text()
        assert self.questions() == 1
        assert not self.notes()
        assert not self.record.exists()
        assert not self.drops()

    def run(self, where: Any = None, name: str = "", instead: Callable[..., Any] = _fail) -> Any:
        """One run, with *name* of the module *where* replaced. Its exit code."""
        with self.monkeypatch.context() as patch:
            hits: list[int] = []
            if where is not None:

                def replaced(*args: Any, **kwargs: Any) -> Any:
                    hits.append(1)
                    return instead(*args, **kwargs)

                patch.setattr(where, name, replaced)
            try:
                code: Any = run(_store_over(self.root), batch_mode=self.transport == "batch")
            except Killed:
                code = "killed"
            if where is not None:
                assert hits, f"{name} was not reached"
        return code

    def times_on_page(self) -> int:
        return self.page.read_text().count("Merged note from")

    def new_pages(self) -> list[Path]:
        return sorted((self.root / "wiki").glob("*widgetone*.md"))

    def questions(self) -> int:
        return self.queue.read_text().count("- [ ]") if self.queue.exists() else 0

    def notes(self) -> list[Path]:
        return sorted((self.root / "raw").rglob("*.md"))


@pytest.fixture(params=TRANSPORTS)
def corpus(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Corpus:
    return Corpus(tmp_path, monkeypatch, request.param)


@pytest.mark.parametrize("instead", [_fail, _kill])
@pytest.mark.parametrize("name", ["for_the_public_queue", "tier4_escalate"])
def test_a_question_that_cannot_be_saved_leaves_every_page_alone(
    corpus: Corpus, name: str, instead: Callable[..., Any]
) -> None:
    before = corpus.page.read_bytes()
    for _ in range(3):
        assert corpus.run(corpus.target, name, instead) != 0
        assert corpus.page.read_bytes() == before
        assert not corpus.new_pages()
        assert len(corpus.notes()) == 1

    assert corpus.run() == 0
    assert corpus.times_on_page() == 1
    assert len(corpus.new_pages()) == 1
    assert corpus.questions() == 1
    assert not corpus.notes()


def test_a_question_about_a_page_to_come_says_so() -> None:
    made = WikiEntity(uid="u1", type="concept", name="Widget One")
    asked = [
        EscalationItem("s/a.md", name, "ambiguous", "Which one?\n\nThe text.")
        for name in ("widget one", "Acme Corp")
    ]
    first, second = about_pages_to_come(asked, [made])
    assert first.description == (
        "Which one? When this was asked, the page did not exist yet.\n\nThe text."
    )
    assert second == asked[1]


def _refuse_new_page(*args: Any, **kwargs: Any) -> bool:
    return "create" not in kwargs["source"] and _ADMIT(*args, **kwargs)


_ADMIT = batch.admit_page_write

#: What can go wrong after the first page write: where, in batch and in live, and how.
STEPS: dict[str, tuple[Any, Any, str, str, Callable[..., Any]]] = {
    "related pages": (batch, compile_file, "stamp_related_edges", "", _fail),
    "place of the new page": (batch, compile_file, "destination_for_new_entity", "", _fail),
    "check of the new page": (batch, compile_file, "validate_wiki_meta", "", _fail),
    "new page refused": (batch, compile_file, "admit_page_write", "", _refuse_new_page),
    "contact record": (None, compile_file, "record_correspondent_contact", "", _fail),
    "card": (batch, librarian, "card_kept", "", lambda *_a, **_k: False),
    "removal": (batch, librarian, "remove_file", "_remove_raw_with_undo", _fail),
    "killed at the removal": (batch, librarian, "remove_file", "_remove_raw_with_undo", _kill),
}


@pytest.mark.parametrize("step", STEPS)
def test_what_was_done_is_not_done_again(corpus: Corpus, step: str) -> None:
    in_batch, in_live, name, live_name, instead = STEPS[step]
    where = in_batch if corpus.transport == "batch" else in_live
    if where is None:
        pytest.skip("live only")
    if corpus.transport == "live":
        name = live_name or name

    corpus.run(where, name, instead)
    assert corpus.times_on_page() == 1
    page = corpus.page.read_bytes()
    made = [path.read_bytes() for path in corpus.new_pages()]
    for _ in range(2):
        corpus.run(where, name, instead)
        assert corpus.page.read_bytes() == page
        assert [path.read_bytes() for path in corpus.new_pages()] == made
        assert corpus.questions() == 1
        assert len(corpus.notes()) == 1

    assert corpus.run() == 0
    corpus.all_once()


@pytest.mark.parametrize("name", ["writing", "wrote", "asked"])
def test_a_process_that_ends_around_a_write(corpus: Corpus, name: str) -> None:
    real = getattr(NoteProgress, name)

    def then_end(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs)
        raise Killed

    for instead in (_kill, then_end):
        assert corpus.run(NoteProgress, name, instead) == "killed"
        assert corpus.times_on_page() <= 1
    while corpus.notes():
        assert corpus.run() == 0
    corpus.all_once()


def test_a_page_a_person_edited_meanwhile_stays_as_it_is(corpus: Corpus) -> None:
    for name in ("wrote", "stamp_related_edges"):  # without and with the page marked done
        if name == "wrote":
            corpus.run(NoteProgress, name, _kill)
        else:
            corpus.run(corpus.target, name)
        text = corpus.page.read_text().replace("Original body line.", "By hand, wrote.")
        corpus.page.write_text(text + f"\nAnother line by hand, {name}.\n")
        edited = corpus.page.read_bytes()
        corpus.run(corpus.target, "stamp_related_edges")
        assert corpus.page.read_bytes() == edited
    assert corpus.run() == 0
    assert corpus.page.read_bytes() == edited
    assert b"By hand, wrote." in edited
    corpus.all_once()


def test_a_page_that_was_put_back_gets_the_text_again(corpus: Corpus) -> None:
    before = corpus.page.read_bytes()
    corpus.run(corpus.target, "stamp_related_edges")
    corpus.page.write_bytes(before)
    assert corpus.run() == 0
    corpus.all_once()


def test_a_note_that_was_changed_is_compiled_again(corpus: Corpus) -> None:
    corpus.run(corpus.target, "stamp_related_edges")
    [note] = corpus.notes()
    note.write_text(NOTE + "Acme Corp also rows.\n")
    assert corpus.run() == 0
    assert corpus.times_on_page() == 2
    assert not corpus.notes()


def test_a_note_over_its_limit_does_not_add_to_the_page_it_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live only: what was done before the limit is kept, and the note is tried again."""
    corpus = Corpus(tmp_path, monkeypatch, "live")
    settings = corpus.root / "athenaeum.yaml"
    settings.write_text(settings.read_text() + "  raw_file_max_api_calls: 1\n")
    corpus.run()
    [made] = corpus.new_pages()
    first = made.read_bytes()
    waits = corpus.root / "wiki" / "_quarantine_candidates.json"
    for _ in range(2):
        waits.unlink()  # so that the next run does not leave the note waiting
        corpus.run()
        assert waits.exists()  # it was compiled, and was over the limit again
        assert made.read_bytes() == first
    assert corpus.notes()


def test_two_notes_with_one_text_both_arrive(corpus: Corpus) -> None:
    [note] = corpus.notes()
    other = note.with_name(note.name.replace("aabbccd0", "aabbccd9"))
    shutil.copyfile(note, other)
    for _ in range(2):
        corpus.run(corpus.target, "stamp_related_edges")
        assert corpus.times_on_page() == 2
    assert corpus.run() == 0
    text = corpus.page.read_text()
    for path in (note, other):
        assert text.count(f"Merged note from sessions/{path.name}") == 1
    assert not corpus.notes()
    assert not corpus.record.exists()


def test_another_machine_knows_what_was_done(
    corpus: Corpus, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus.run(corpus.target, "stamp_related_edges")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "another-cache"))
    assert corpus.run() == 0
    corpus.all_once()


@pytest.mark.parametrize("found", [b"{", b"[]", b'{"x": 1}', b"\xff", None])
def test_a_record_that_cannot_be_read_holds_nothing_back(
    corpus: Corpus, found: bytes | None, caplog: pytest.LogCaptureFixture
) -> None:
    corpus.run(corpus.target, "stamp_related_edges")
    if found is None:
        corpus.record.unlink()
    else:
        corpus.record.write_bytes(found)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert corpus.run() == 0
    assert corpus.times_on_page() == 2  # at worst once more, and never lost
    assert (f"{NOTE_PROGRESS_NAME} cannot be read" in caplog.text) is (found is not None)
    assert not corpus.notes()
    assert not corpus.record.exists()


def test_a_record_that_cannot_be_written_holds_nothing_back(
    corpus: Corpus, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert corpus.run(note_progress._File, "_write") == 0
    assert f"{NOTE_PROGRESS_NAME} cannot be written" in caplog.text
    corpus.all_once()


def test_a_raw_file_that_cannot_be_removed_ends_only_its_note(
    corpus: Corpus, caplog: pytest.LogCaptureFixture
) -> None:
    [first] = corpus.notes()
    second = first.with_name(first.name.replace("20240410", "20240411"))
    second.write_text("Acme Corp rows.\n")
    live = corpus.transport == "live"
    where, name = (librarian, "_remove_raw_with_undo") if live else (batch, "remove_file")
    real = getattr(where, name)

    def not_the_first(*args: Any, **kwargs: Any) -> Any:
        if first in args:
            raise OSError("injected")
        return real(*args, **kwargs)

    with caplog.at_level(logging.ERROR):
        assert corpus.run(where, name, not_the_first) == 1
    assert corpus.notes() == [first]
    assert first.name in caplog.text
    assert corpus.times_on_page() == 2


TYPED = (
    "---\nuid: ee55ff66\ntype: concept\nname: Lantern Oil\n---\n\n"
    "# Lantern Oil\n\nBurns for long.\n"
)


@pytest.mark.parametrize("instead", [_fail, _kill])
def test_a_page_made_straight_from_a_typed_note_gets_its_text_once(
    corpus: Corpus, instead: Callable[..., Any]
) -> None:
    [note] = corpus.notes()
    note.write_text(TYPED)
    live = corpus.transport == "live"
    where, name = (librarian, "_remove_raw_with_undo") if live else (batch, "remove_file")
    wiki = corpus.root / "wiki"

    corpus.run(where, name, instead)
    [page] = wiki.glob("ee55ff66*.md")
    made = page.read_bytes()
    corpus.run(where, name, instead)
    assert page.read_bytes() == made

    assert corpus.run() == 0
    assert page.read_bytes() == made
    assert not corpus.notes() and not corpus.record.exists() and not corpus.drops()


def test_nobody_is_told_that_nothing_was_written_when_it_was(corpus: Corpus) -> None:
    """The second time the person has a page, so the classifier has to give its id. One that
    gives the name again is not asked about: an earlier run wrote what the note says."""
    [note] = corpus.notes()
    note.write_text("Bo Brackenfold sails.\n")
    said = {"tags": [], "access": "internal", "observations": "Sails."}
    people = json.dumps([{"name": "Bo Brackenfold", "entity_type": "person", **said}])

    def say(params: dict[str, Any]) -> str:
        return people if params["model"] == DEFAULT_CLASSIFY_MODEL else _scripted_responder(params)

    client = _FakeClient(say, allow_sync=True)
    corpus.monkeypatch.setattr("anthropic.Anthropic", lambda **_kwargs: client)
    where = batch if corpus.transport == "batch" else librarian

    assert corpus.run(where, "card_kept", _kill) == "killed"
    [page] = (corpus.root / "wiki").glob("*bo-brackenfold*.md")
    made = page.read_bytes()
    assert corpus.run() == 0

    assert page.read_bytes() == made
    assert corpus.questions() == 0 and not corpus.notes()
    [row] = corpus.drops().splitlines()  # it is not asked about, and not left out in silence
    assert json.loads(row)["reason"] == ALREADY_WRITTEN and "Sails." not in row


BO = "---\nuid: bbbb9999\ntype: person\nname: Bo Brackenfold\n---\n\n# Bo Brackenfold\n\nText.\n"


@pytest.mark.parametrize("collected", [False, True])
def test_what_reached_no_page_is_asked_again_when_the_queue_was_put_back(
    corpus: Corpus, collected: bool, content_reader: Any
) -> None:
    """The person had a page before the note. One statement has his id and is written, the
    other only his name: that the page has the first says nothing about the second."""
    if collected and corpus.transport == "live":
        pytest.skip("batch only")
    wiki = corpus.root / "wiki"
    page = wiki / "bbbb9999-bo-brackenfold.md"
    page.write_text(BO)
    [note] = corpus.notes()
    note.write_text("Bo Brackenfold sails. He owes the harbour money.\n")
    said = {"tags": [], "access": "internal"}
    owes = {"name": "Bo Brackenfold", "entity_type": "person", "observations": "Owes money."}
    found = [{"candidate_uid": "bbbb9999", "observations": "Sails."} | said, owes | said]

    def say(params: dict[str, Any]) -> str:
        if params["model"] == DEFAULT_CLASSIFY_MODEL:
            return json.dumps(found)
        return _scripted_responder(params)

    client = _FakeClient(say, allow_sync=True)
    corpus.monkeypatch.setattr("anthropic.Anthropic", lambda **_kwargs: client)
    where = batch if corpus.transport == "batch" else librarian
    assert corpus.run(where, "card_kept", _kill) == "killed"
    written = page.read_bytes()
    assert b"Merged note from" in written and corpus.questions() == 1
    corpus.queue.unlink()

    if collected:
        for name in ("process_batch_run", "collect_pending_batches"):
            known = partial(getattr(batch, name), person_registry=PersonRegistry(wiki))
            corpus.monkeypatch.setattr(deadline, name, known)
        client.batches._never_end = True
        past = time.monotonic() - 1
        sent = deadline._apply(corpus.root, client, TokenUsage(), content_reader, deadline=past)
        assert len(sent.in_flight_refs) == 1
        client.batches._never_end = False
        deadline._collect(corpus.root, client, TokenUsage(), content_reader)
    else:
        assert corpus.run() == 0

    assert page.read_bytes() == written and not corpus.notes()
    assert corpus.questions() == 1 and "Owes money." in corpus.queue.read_text()


# --- the record itself ------------------------------------------------------


@pytest.fixture
def note(corpus: Corpus) -> Callable[..., NoteProgress]:
    """A fresh look at the progress of the note, as a new run has it."""
    store = _store_over(corpus.root)

    def look(**changes: Any) -> NoteProgress:
        from athenaeum.storage import content_reader_for

        [path] = corpus.notes()
        raw = RawFile(
            path, "sessions", "20240410T120000Z", "aabbccd0", reader=content_reader_for(corpus.root)
        )
        assert raw.content
        for name, value in changes.items():
            setattr(raw, name, value)
        return NoteProgress(store, raw)

    return look


QUESTION = EscalationItem("s/a.md", "Jane Example", "ambiguous", "Is it Jane Example?")


def _asked(look: NoteProgress, corpus: Corpus, *, private: bool) -> None:
    """QUESTION goes to the queue, as ``tier4_escalate`` puts it there."""
    assert look.unasked([QUESTION]) == [QUESTION]
    tier4_escalate([QUESTION], corpus.queue, config={}, store=_store_over(corpus.root))
    look.asked([QUESTION], [QUESTION], private=private)


def test_the_record_says_nothing(corpus: Corpus, note: Callable[..., NoteProgress]) -> None:
    look = note()
    text = corpus.page.read_text() + "\nAcme Corp has sailed since spring.\n"
    look.writing(corpus.page, text)
    corpus.page.write_text(text)
    look.wrote(corpus.page)
    _asked(look, corpus, private=False)

    found = corpus.record.read_text()
    [(key, entry)] = json.loads(found).items()
    assert sorted(what[:2] for what in entry) == ["p ", "q "]
    marks = [key, *(what[2:] for what in entry), *(m for marks in entry.values() for m in marks)]
    assert all(mark.isalpha() and len(mark) == 32 for mark in marks)
    for word in ("acme", "jane", "sessions", corpus.notes()[0].stem):
        assert word not in found.lower()
    # With the same words but without the bytes of the note, no mark comes out the same.
    guess = note(_read_hash="0" * 64)
    assert not guess.has_text(corpus.page)
    assert guess.unasked([QUESTION]) == [QUESTION]
    assert note().has_text(corpus.page)
    assert note().unasked([QUESTION]) == []


def test_what_is_private_is_only_in_the_cache(
    corpus: Corpus, note: Callable[..., NoteProgress], tmp_path: Path
) -> None:
    away = tmp_path / "private"
    away.mkdir()
    page = away / "jane-example.md"
    page.write_text("---\nuid: 0123456789abcdef\n---\n\nA line of the note.\n")
    look = note()
    look.wrote(page)
    _asked(look, corpus, private=True)
    assert not corpus.record.exists()  # not even an entry
    assert note().has_text(page)
    assert note().unasked([QUESTION]) == []

    look.wrote(corpus.page)
    [entry] = json.loads(corpus.record.read_text()).values()
    assert len(entry) == 1  # no more than the public page gives
    look.finished()
    assert not corpus.record.exists()
    assert not note().has_text(page)


def test_all_of_a_private_note_is_only_in_the_cache(
    corpus: Corpus, note: Callable[..., NoteProgress]
) -> None:
    class Guard:
        restricted = True

    look = note(note_guard=Guard())
    look.wrote(corpus.page)
    assert not corpus.record.exists()
    assert note().has_text(corpus.page)


# --- only what is there now counts -------------------------------------------


def _line_of(corpus: Corpus, path: Path) -> int:
    return corpus.page.read_text().count(f"Merged note from sessions/{path.name}")


def _first_try(corpus: Corpus) -> str:
    """One try that wrote the page and then failed. The page as it was before."""
    before = corpus.page.read_text()
    corpus.run(corpus.target, "stamp_related_edges")
    assert corpus.times_on_page() == 1
    return before


def test_a_page_put_back_and_then_edited_gets_the_text_again(corpus: Corpus) -> None:
    before = _first_try(corpus)
    corpus.page.write_text(before + "\nOne line by hand.\n")
    assert corpus.run() == 0
    assert "One line by hand." in corpus.page.read_text()
    corpus.all_once()


def test_a_page_put_back_and_written_by_another_note_gets_the_text_again(corpus: Corpus) -> None:
    before = _first_try(corpus)
    corpus.page.write_text(before)
    [path] = corpus.notes()
    other = path.with_name("20240409T120000Z-aabbccd7.md")
    other.write_text("Acme Corp rows.\n")
    assert corpus.run() == 0
    assert [_line_of(corpus, path), _line_of(corpus, other)] == [1, 1]


def test_an_older_version_of_the_page_gets_the_text_again(corpus: Corpus) -> None:
    now = corpus.page.read_text()
    corpus.page.write_text(now + "\nA line that came later.\n")
    _first_try(corpus)
    corpus.page.write_text(now)
    assert corpus.run() == 0
    corpus.all_once()


def test_a_sync_that_kept_the_other_side_loses_nothing(corpus: Corpus) -> None:
    base = corpus.page.read_text()
    _first_try(corpus)
    mine = corpus.page.read_text()
    theirs = base.replace("Original body line.", "The line as the other machine has it.")
    merged = merge_page(base, mine.replace("Original body line.", "Mine."), theirs)
    assert "The line as the other machine has it." in merged.text
    corpus.page.write_text(merged.text)
    assert corpus.run() == 0
    corpus.all_once()


def test_a_heading_another_note_brought_is_no_proof(corpus: Corpus) -> None:
    """The process ended before the page was written, then another note wrote to it."""

    def say(params: dict[str, Any]) -> str:
        said = Corpus._say(params)
        if "## Existing page content" not in params["messages"][0]["content"]:
            return said
        text = json.loads(said)["ops"][0]["text"]
        shared = "## Notes from the meetings\n\nHeard at the quay this week.\n\n"
        return json.dumps({"ops": [{"op": "append_section", "text": shared + text}]})

    client = _FakeClient(say, allow_sync=True)
    corpus.monkeypatch.setattr("anthropic.Anthropic", lambda **_kwargs: client)
    real = NoteProgress.writing

    def then_end(*args: Any) -> None:
        real(*args)
        raise Killed

    assert corpus.run(NoteProgress, "writing", then_end) == "killed"
    assert corpus.times_on_page() == 0
    [path] = corpus.notes()
    path.with_name("20240409T120000Z-aabbccd7.md").write_text("Acme Corp rows.\n")
    assert corpus.run() == 0
    assert _line_of(corpus, path) == 1


@pytest.mark.parametrize(
    "added", ["## Heard at the quay", "---", "***", "Original body line."],
    ids=["heading", "rule", "stars", "a line that is there"],
)
def test_an_update_of_nothing_but_little_lines_is_not_added_at_every_try(
    corpus: Corpus, added: str
) -> None:
    def say(params: dict[str, Any]) -> str:
        if "## Existing page content" in params["messages"][0]["content"]:
            return json.dumps({"ops": [{"op": "append_section", "text": added}]})
        return Corpus._say(params)

    client = _FakeClient(say, allow_sync=True)
    corpus.monkeypatch.setattr("anthropic.Anthropic", lambda **_kwargs: client)
    there = corpus.page.read_text().splitlines().count(added)
    corpus.run(corpus.target, "stamp_related_edges")
    page = corpus.page.read_bytes()
    assert page.decode().splitlines().count(added) == there + 1
    corpus.run(corpus.target, "stamp_related_edges")
    assert corpus.page.read_bytes() == page
    assert corpus.run() == 0
    assert corpus.page.read_bytes() == page


def test_a_question_that_is_not_in_the_queue_any_more_is_asked_again(corpus: Corpus) -> None:
    before = _first_try(corpus)
    corpus.page.write_text(before)
    corpus.queue.unlink()
    assert corpus.run() == 0
    corpus.all_once()


def test_a_question_that_was_answered_is_not_asked_again(corpus: Corpus) -> None:
    _first_try(corpus)
    archive = corpus.queue.with_name("_pending_questions_archive.md")
    archive.write_text(corpus.queue.read_text().replace("- [ ]", "- [x]"))
    corpus.queue.write_text("# Pending Questions\n")
    assert corpus.run() == 0
    assert corpus.questions() == 0
    assert corpus.times_on_page() == 1


def test_a_new_question_about_a_page_that_has_the_text_is_asked(
    corpus: Corpus, note: Callable[..., NoteProgress]
) -> None:
    _first_try(corpus)
    new = replace(QUESTION, compiled_page=corpus.page.name)
    assert note().unasked([new]) == [new]


@pytest.mark.parametrize("change", ["removed", "edited"])
def test_the_entry_of_a_note_that_is_gone_goes_at_the_next_run(
    corpus: Corpus, change: str
) -> None:
    _first_try(corpus)
    [path] = corpus.notes()
    if change == "removed":
        path.unlink()
    else:
        path.write_text("Nothing of this kind.\n")
        corpus.monkeypatch.setattr(
            "anthropic.Anthropic",
            lambda **_kwargs: _FakeClient(lambda _params: "[]", allow_sync=True),
        )
    assert corpus.run() == 0
    assert not corpus.record.exists()


def test_one_undo_copy_is_kept_of_a_removed_raw_file(corpus: Corpus) -> None:
    copies = []
    real = undo._put_entry

    def counted(*args: Any, **kwargs: Any) -> Any:
        copies.append(f"{args} {kwargs}")
        return real(*args, **kwargs)

    corpus.monkeypatch.setattr(undo, "_put_entry", counted)
    [path] = corpus.notes()
    assert corpus.run() == 0
    assert len([copy for copy in copies if path.name in copy]) == 1


def test_a_merge_of_two_machines_asks_for_what_either_did() -> None:
    def side(**notes: dict[str, list[str]]) -> bytes:
        return json.dumps(notes).encode()

    mine = side(a={"p one": ["x"]}, b={"q two": ["y"]})
    theirs = side(a={"p one": ["z", "x"], "p three": ["w"]})
    merged = merge_progress(mine, theirs)
    assert merged == merge_progress(theirs, mine)
    assert merged is not None
    assert json.loads(merged) == {
        "a": {"p one": ["x", "z"], "p three": ["w"]},
        "b": {"q two": ["y"]},
    }
    assert merge_progress(None, theirs) == merge_progress(theirs)
    assert merge_progress(b"{", theirs) == merge_progress(theirs)
    assert merge_progress(None, None) is None


def test_sync_merges_the_record_by_its_own_rule() -> None:
    from athenaeum.sync_integrate import PageRoot, _classify

    roots = (PageRoot(rel="wiki"),)
    assert _classify(f"wiki/{note_progress.NOTE_PROGRESS_NAME}", roots)[0] == "note-progress"
