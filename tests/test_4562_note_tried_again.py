# SPDX-License-Identifier: Apache-2.0
"""A note that is tried again adds nothing twice (athenaeum#4562), batch and live.

A note's pages are written one after the other, and its raw file is removed last. What can
fail on the way is made to fail for three runs here, then the fourth run is left alone.
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch, compile_file, librarian, note_progress
from athenaeum.librarian import run
from athenaeum.models import EscalationItem, RawFile, WikiEntity
from athenaeum.note_progress import NOTE_PROGRESS_NAME, NoteProgress, merge_progress
from athenaeum.questions_aside import about_pages_to_come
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
            assert where is None or hits, f"{name} was not reached"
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


@pytest.mark.parametrize("found", [b"{", b"[]", b'{"notes": {"x": 1}}', b"\xff", None])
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
        assert corpus.run(NoteProgress, "_write") == 0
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


def test_the_record_says_nothing(corpus: Corpus, note: Callable[..., NoteProgress]) -> None:
    look = note()
    text = corpus.page.read_text() + "\nAcme Corp has sailed since spring.\n"
    look.writing(corpus.page, text)
    look.wrote(corpus.page, text)
    look.asked([QUESTION], private=False)

    found = corpus.record.read_text()
    [(key, entry)] = json.loads(found)["notes"].items()
    assert set(entry) == {"at", "did"}
    assert len(entry["at"]) == 10  # a day, no time
    assert all(mark.isalpha() and len(mark) == 32 for mark in (key, *entry["did"]))
    for word in ("acme", "jane", "sessions", corpus.notes()[0].stem):
        assert word not in found.lower()
    # With the same words but without the bytes of the note, no mark comes out the same.
    guess = note(_read_hash="0" * 64)
    assert not guess.has_text(corpus.page)
    assert guess.unasked([QUESTION]) == [QUESTION]
    assert note().unasked([QUESTION]) == []


def test_what_is_private_is_only_in_the_cache(
    corpus: Corpus, note: Callable[..., NoteProgress], tmp_path: Path
) -> None:
    away = tmp_path / "private"
    away.mkdir()
    page = away / "jane-example.md"
    text = "---\nuid: 0123456789abcdef\n---\n\nA line that is long enough to tell.\n"
    look = note()
    look.writing(page, text)
    page.write_text(text)
    look.wrote(page, text)
    look.asked([QUESTION], private=True)
    assert not corpus.record.exists()  # not even an entry
    assert note().has_text(page)
    assert note().unasked([QUESTION]) == []

    public = corpus.page.read_text()
    look.wrote(corpus.page, public)
    [entry] = json.loads(corpus.record.read_text())["notes"].values()
    assert len(entry["did"]) == 1  # no more than the public page gives
    look.finished()
    assert not corpus.record.exists()
    assert not note().has_text(page)


def test_all_of_a_private_note_is_only_in_the_cache(
    corpus: Corpus, note: Callable[..., NoteProgress]
) -> None:
    class Guard:
        restricted = True

    look = note(note_guard=Guard())
    look.wrote(corpus.page, corpus.page.read_text())
    assert not corpus.record.exists()
    assert note().has_text(corpus.page)


def test_an_entry_nobody_touched_for_long_is_dropped(
    corpus: Corpus, note: Callable[..., NoteProgress]
) -> None:
    old = {"at": "2020-01-01", "did": []}
    corpus.record.write_text(json.dumps({"notes": {"old": old}}))
    note().asked([QUESTION], private=False)
    assert "old" not in json.loads(corpus.record.read_text())["notes"]


def test_a_merge_of_two_machines_keeps_what_either_did() -> None:
    def side(**notes: tuple[str, list[str]]) -> bytes:
        return json.dumps(
            {"notes": {k: {"at": at, "did": did} for k, (at, did) in notes.items()}}
        ).encode()

    mine = side(a=("2026-01-02", ["x"]), b=("2026-01-01", ["y"]))
    theirs = side(a=("2026-01-01", ["z", "x"]))
    merged = merge_progress(mine, theirs)
    assert merged == merge_progress(theirs, mine)
    assert merged is not None
    assert json.loads(merged)["notes"] == {
        "a": {"at": "2026-01-02", "did": ["x", "z"]},
        "b": {"at": "2026-01-01", "did": ["y"]},
    }
    assert merge_progress(None, theirs) == merge_progress(theirs)
    assert merge_progress(b"{", theirs) == merge_progress(theirs)
    assert merge_progress(None, None) is None


def test_sync_merges_the_record_by_its_own_rule() -> None:
    from athenaeum.sync_integrate import PageRoot, _classify

    roots = (PageRoot(rel="wiki"),)
    assert _classify(f"wiki/{note_progress.NOTE_PROGRESS_NAME}", roots)[0] == "note-progress"
