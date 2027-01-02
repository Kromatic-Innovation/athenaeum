# SPDX-License-Identifier: Apache-2.0
"""A note that also gave text to a private page is quoted in no public file when it is tried
again (athenaeum#4562, athenaeum#4588, athenaeum#4589).

Every person, organisation and address is invented.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch as batch_mod
from athenaeum import librarian
from athenaeum.models import TokenUsage
from athenaeum.note_names import WITHHELD_TEXT, is_note_id
from athenaeum.note_progress import ALREADY_WRITTEN
from athenaeum.person_registry import PersonRegistry
from athenaeum.storage import facade_for, load_config
from tests import test_batch_deadline_4159 as deadline
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    DEFAULT_CLASSIFY_MODEL,
    Model,
    compile_store,
    note,
    page,
    seed,
)
from tests.test_batch_mode import _open_stores  # noqa: F401 - used by name
from tests.test_page_rules import cache, config, git  # noqa: F401 - used by name

WORD = "zzsecret"
TEXT = f"Bo Brackenfold sails. He keeps the {WORD} under the clock.\n"
SAID = {"tags": [], "access": "internal"}
BO = {"name": "Bo Brackenfold", "entity_type": "person", "observations": "Sails.", **SAID}
RULE = {"name": "Clock Rule", "entity_type": "principle", "observations": f"The {WORD}.", **SAID}
WAYS = pytest.mark.parametrize("way", ["live", "batch", "collected"])
MACHINES = pytest.mark.parametrize("elsewhere", [False, True], ids=["here", "elsewhere"])


class Killed(BaseException):
    """Stands for a process that ends: nothing in the package catches it."""


class _Finds(Model):
    def __init__(self, found: list[dict[str, Any]], merge: str = "More.") -> None:
        super().__init__({})
        self.found, self.text = found, merge
        self.meanwhile: Callable[[], Any] | None = None

    def respond(self, params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        if "## Entity to create" in user:
            return "# A page\n\nText of it.\n"
        if "## Existing page content" in user:
            ops = [{"op": "append_section", "text": self.text}] if self.text else []
            return json.dumps({"ops": ops})
        if params["model"] == DEFAULT_CLASSIFY_MODEL:
            if self.meanwhile is not None:
                self.meanwhile()
            return json.dumps(self.found)
        return super().respond(params)


ROUTE: dict[str, Any] = {"routes": [{"page_type": "principle", "to": ["vault"]}]}


def _root(tmp_path: Path, text: str, *, apart: dict[str, Any] = ROUTE, **pages: str) -> Path:
    """A store with git that sends each page of the type ``principle`` to the vault, or keeps
    what *apart* says."""
    cfg = config(history="git", **apart)
    cfg["librarian"] = {"stuck_file_backoff_base_seconds": 0}
    company = {COMPANY_PAGE: page(COMPANY_UID, "company", "Larkspur Press")}
    root = seed(tmp_path / "k", cfg, pages=company | {f"{k}.md": v for k, v in pages.items()})
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "start")
    note(root, 0, text)
    return root


def _stopped(root: Path, way: str, found: list[dict[str, Any]]) -> None:
    """One run that ends once the pages are written and before the note is used up."""

    def kill(*_args: Any, **_kwargs: Any) -> Any:
        raise Killed

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(librarian if way == "live" else batch_mod, "card_kept", kill)
        with pytest.raises(Killed):
            compile_store(root, _Finds(found), patch, batch=way != "live")
    assert [p for p in (root / "vault").rglob("*.md") if "Clock Rule" in p.read_text()]


def _again(
    root: Path, way: str, found: list[dict[str, Any]], reader: Any, elsewhere: bool = False,
    meanwhile: Callable[[], Any] | None = None,
) -> None:  # fmt: skip
    """The next run. *way* ``collected``: its batch ends after the run that sent it.
    *elsewhere*: with the cache of another machine, which has seen nothing yet. *meanwhile*
    happens while the classifier has the note."""
    with pytest.MonkeyPatch.context() as patch:
        if elsewhere:
            patch.setenv("ATHENAEUM_CACHE_DIR", str(root.parent / "another-cache"))
        if way != "collected":
            model = _Finds(found)
            model.meanwhile = meanwhile
            assert compile_store(root, model, patch, batch=way == "batch") == 0
            return
        client = _Finds(found).client
        people, settings = PersonRegistry(root / "wiki"), load_config(root)

        def known(real: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            return real(*args, **{**kwargs, "config": settings, "person_registry": people})

        for name in ("process_batch_run", "collect_pending_batches"):
            patch.setattr(deadline, name, partial(known, getattr(batch_mod, name)))
        patch.setattr(deadline, "_store_over", lambda root: facade_for(root, settings))
        client.batches._never_end = True
        past = time.monotonic() - 1
        sent = deadline._apply(root, client, TokenUsage(), reader, deadline=past)
        assert len(sent.in_flight_refs) == 1
        if meanwhile is not None:
            meanwhile()
        client.batches._never_end = False
        deadline._collect(root, client, TokenUsage(), reader)


def _public(root: Path, word: str = WORD) -> list[str]:
    """Where *word* is under ``wiki/``, now and in its history."""
    now = [p.name for p in (root / "wiki").rglob("*") if p.is_file() and word in p.read_text()]
    return now + git(root, "log", "--all", "--format=%h", f"-S{word}", "--", "wiki").split()


def _queue(root: Path) -> str:
    path = root / "wiki" / "_pending_questions.md"
    return path.read_text() if path.exists() else ""


#: Each way on each machine for a note with and without a type. What the classifier says of
#: the page has no part in the row: it is a statement wherever the row could show it (an open
#: type, on another machine), and a statement or nothing in turn in the other cases.
_ROWS = [
    pytest.param(
        way, elsewhere, f"He keeps the {WORD}." if stated else "", typed,
        id="-".join(
            (
                "an open type" if typed else "no type",
                "a statement" if stated else "no text",
                "elsewhere" if elsewhere else "here",
                way,
            )
        ),
    )
    for w, way in enumerate(("live", "batch", "collected"))
    for elsewhere in (False, True)
    for typed in (False, True)
    for stated in [(typed and elsewhere) or (w + elsewhere + typed) % 2 == 0]
]  # fmt: skip


@pytest.mark.parametrize(("way", "elsewhere", "said", "typed"), _ROWS)
def test_the_row_about_a_statement_names_the_note_and_the_reason_only(
    tmp_path: Path, cache: Path, way: str, said: str, typed: bool,  # noqa: F811
    elsewhere: bool, content_reader: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    root = _root(tmp_path, f"---\ntype: note\n---\n\n{TEXT}" if typed else TEXT)
    _stopped(root, way, [BO, RULE])
    caplog.clear()
    with caplog.at_level("INFO"):
        _again(root, way, [BO | {"observations": said}], content_reader, elsewhere)

    rows = [json.loads(line) for line in (root / "wiki" / "_drops.jsonl").open()]
    [row] = [row for row in rows if row["reason"] == ALREADY_WRITTEN]
    if typed and elsewhere:  # nothing there says that the note may not be named
        assert row["excerpt"] == "" and row["raw_ref"].startswith("sessions/")
    else:
        assert row["excerpt"] == WITHHELD_TEXT and is_note_id(row["raw_ref"])
    assert _public(root) == []
    [line] = [r.getMessage() for r in caplog.records if ALREADY_WRITTEN in r.getMessage()]
    assert "Bo" not in line and WORD not in line
    assert not list((root / "raw").rglob("*.md")) and _queue(root).count("- [ ]") == 0


@WAYS
@MACHINES
def test_a_question_of_the_next_run_does_not_quote_the_note(
    tmp_path: Path, cache: Path, way: str, elsewhere: bool, content_reader: Any  # noqa: F811
) -> None:
    """The next answer of the classifier has nothing about the private page any more."""
    root = _root(tmp_path, f"kim@far.example.com told us.\n{TEXT}")
    _stopped(root, way, [BO, RULE])
    _again(root, way, [BO | {"name": "kim@far.example.com"}], content_reader, elsewhere)
    assert _queue(root).count("- [ ]") == 1
    assert _public(root) == []


@WAYS
@MACHINES
def test_a_note_that_made_pages_is_not_one_that_nothing_was_made_from(
    tmp_path: Path, cache: Path, way: str, elsewhere: bool, content_reader: Any  # noqa: F811
) -> None:
    """The next run finds nothing in it. A row for a dropped note would quote it."""
    root = _root(tmp_path, TEXT)
    _stopped(root, way, [BO, RULE])
    _again(root, way, [], content_reader, elsewhere)
    assert not list((root / "raw").rglob("*.md"))
    assert not (root / "wiki" / "_drops.jsonl").exists() and _public(root) == []


@WAYS
@MACHINES
def test_the_question_about_the_sender_names_nobody(
    tmp_path: Path, cache: Path, way: str, elsewhere: bool, content_reader: Any  # noqa: F811
) -> None:
    head = "---\ncorrespondent_email: cy@far.example.com\ncorrespondent_name: Cy Otherone\n---\n"
    root = _root(tmp_path, head + TEXT)
    with pytest.MonkeyPatch.context() as patch:
        # The process ends before the step of the sender.
        patch.setattr("athenaeum.tier0_marks.resolve_correspondent_page", _end)
        with pytest.raises(Killed):
            compile_store(root, _Finds([BO, RULE]), patch, batch=way != "live")
    _again(root, way, [], content_reader, elsewhere)
    assert _queue(root).count("- [ ]") == 1
    assert _public(root, "Cy Otherone") == [] and _public(root) == []


def _end(*_args: Any, **_kwargs: Any) -> Any:
    raise Killed


@pytest.mark.parametrize("way", ["live", "batch"])
@pytest.mark.parametrize("merge", ["More.", ""], ids=["an update", "nothing to add"])
def test_a_request_in_a_note_with_the_uid_of_a_private_page(
    tmp_path: Path, cache: Path, way: str, merge: str  # noqa: F811
) -> None:
    """The page is still in the wiki, and of a type that goes to the vault."""
    text = f"Do not email kim@far.example.com or lee@far.example.com about the {WORD}."
    private = page("bbbb9999", "principle", "Clock Rule")
    root = _root(tmp_path, f"---\nuid: bbbb9999\n---\n{text}\n", **{"bbbb9999-clock-rule": private})
    with pytest.MonkeyPatch.context() as patch:
        compile_store(root, _Finds([], merge), patch, batch=way == "batch")
    assert _public(root) == []


LABELS = {"order": ["open", "internal", "confidential"], "unlabelled": "internal"}


@pytest.mark.parametrize("way", ["live", "batch"])
@MACHINES
@pytest.mark.parametrize(
    ("apart", "private"),
    [(ROUTE, True), ({"labels": LABELS | {"private_part": {"store": "vault"}}}, True), ({}, False)],
    ids=["route", "label", "nothing private"],
)
def test_a_note_another_machine_began_may_have_a_private_page(
    tmp_path: Path, cache: Path, way: str, elsewhere: bool, apart: dict[str, Any],  # noqa: F811
    private: bool, content_reader: Any,
) -> None:  # fmt: skip
    """The first run asks one question and ends before it writes a page. The file in the store
    does not say whether there was a private one, so elsewhere nobody can know."""
    root = _root(tmp_path, f"kim@far.example.com told us.\n{TEXT}", apart=apart)
    kim = BO | {"name": "kim@far.example.com"}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("athenaeum.note_progress.NoteProgress.writing", _end)
        with pytest.raises(Killed):
            compile_store(root, _Finds([kim, BO]), patch, batch=way == "batch")
    (root / "wiki" / "_pending_questions.md").unlink()

    _again(root, way, [kim], content_reader, elsewhere)

    quiet = private and elsewhere
    # With a rule for a type, a note that gives none may be of that type.
    hidden = quiet or apart is ROUTE
    assert _queue(root).count("- [ ]") == 1
    assert (WORD in _queue(root)) is not quiet
    [row] = [json.loads(line) for line in (root / "wiki" / "_drops.jsonl").open()]
    assert (WORD in row["excerpt"]) is not hidden
    assert is_note_id(row["raw_ref"]) is (apart is ROUTE)


@WAYS
def test_the_row_of_a_note_edited_meanwhile_is_judged_by_what_was_compiled(
    tmp_path: Path, cache: Path, way: str, content_reader: Any  # noqa: F811
) -> None:
    """It gave no type, so it may be a private one. The text that came in since gives one."""
    root = _root(tmp_path, TEXT)
    schema = root / "wiki" / "_schema"
    schema.mkdir(exist_ok=True)
    (schema / "relevance-policy.md").write_text(
        "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n| never | concept | | |\n"
    )
    [raw] = (root / "raw").rglob("*.md")

    def edited() -> None:
        raw.write_text("---\ntype: note\n---\n\nAn open note.\n")

    left = RULE | {"name": "Brass key", "entity_type": "concept"}
    _again(root, way, [BO, left], content_reader, meanwhile=edited)

    assert raw.exists() and _public(root) == []
    drops = root / "wiki" / "_drops.jsonl"
    rows = [json.loads(line) for line in drops.open()] if drops.exists() else []
    assert all(is_note_id(row["raw_ref"]) for row in rows)
    # A batch collected later leaves the changed note alone, for the next run to compile.
    assert len(rows) == (0 if way == "collected" else 1)
