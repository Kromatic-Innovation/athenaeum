# SPDX-License-Identifier: Apache-2.0
"""A note that says nothing of itself, and of which a page in a private place was made, is
neither named nor quoted in a record of the wiki, also when the page was made by an earlier run.

Every person here is invented."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import batch as batch_mod
from athenaeum import compile_file, librarian, wiki_write_guard
from athenaeum.drops import record_drop
from athenaeum.note_names import is_note_id
from athenaeum.storage import gave_to_private_page, note_gives_to_private_page
from athenaeum.stuck_ledger import load_stuck_ledger
from tests.conftest import init_git_repo
from tests.privacy_support import Model, compile_store, opened, seed
from tests.test_batch_mode import DEFAULT_CLASSIFY_MODEL
from tests.test_ledger_rows import _nowhere, _rows
from tests.test_page_rules import config
from tests.test_private_people_in_questions import BATCH

LEFT_OUT: dict[str, Any] = {
    "raw_ref": "sessions/Neo Newcomer visit.md",
    "content": "A part of it.",
    "stage": "other",
    "reason": "not relevant",
    "run_id": "r1",
}
SAID = {"tags": [], "access": "internal"}
OPEN = {"name": "Bo Brackenfold", "entity_type": "person", "observations": "Sails.", **SAID}
KEPT = {"name": "Clock Rule", "entity_type": "principle", "observations": "zzsecret", **SAID}
#: No name: the model finds somebody it cannot make a page of, so a question is asked.
ASKED = {"name": "bo@moss.example.com", "entity_type": "company", "observations": "It is.", **SAID}
FILE = "Neo Newcomer visit.md"
TEXT = "---\ntype: note\n---\n\nBo Brackenfold keeps the zzsecret under the clock.\n"


class Finds(Model):
    def __init__(self, *found: dict[str, Any]) -> None:
        super().__init__({})
        self.found = list(found)

    def respond(self, params: dict[str, Any]) -> str:
        said = params["messages"][0]["content"]
        if "## Entity to create" in said:
            return "# A page\n\nText of it.\n"
        if "## Existing page content" in said:
            return json.dumps({"ops": [{"op": "append_section", "text": "More."}]})
        if params["model"] == DEFAULT_CLASSIFY_MODEL:
            return json.dumps(self.found)
        return super().respond(params)


class Stopped(BaseException):
    pass


@pytest.fixture
def root(tmp_path: Path, monkeypatch: Any) -> Path:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    settings = config(routes=[{"page_type": "principle", "to": ["vault"]}])
    settings["storage"]["history"] = "git"
    settings["librarian"] = {"stuck_file_backoff_base_seconds": 0}
    root = seed(tmp_path / "k", settings)
    (root / ".gitignore").write_text("vault/\nraw/\n", encoding="utf-8")
    init_git_repo(root)
    (root / "raw" / "sessions" / FILE).write_text(TEXT, encoding="utf-8")
    return root


def _stop(*_args: Any, **_kwargs: Any) -> Any:
    raise Stopped


@BATCH
@pytest.mark.parametrize("again", [[OPEN], [], [ASKED], [OPEN, KEPT]])
def test_after_a_run_that_stopped(
    root: Path, again: list[dict[str, Any]], batch: bool
) -> None:
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Stopped):
        patch.setattr(batch_mod if batch else librarian, "card_kept", _stop)
        compile_store(root, Finds(OPEN, KEPT), patch, batch=batch)
    kept = [p for p in (root / "vault").rglob("*.md") if "Clock Rule" in p.read_text("utf-8")]
    for _ in range(2):
        with pytest.MonkeyPatch.context() as patch:
            compile_store(root, Finds(*again), patch, batch=batch)
    assert len(kept) == 1
    _nowhere(root, "zzsecret", "Neo Newcomer", "Clock Rule")
    if (root / "wiki" / "_drops.jsonl").exists():
        assert {is_note_id(row["raw_ref"]) for row in _rows(root)} == {True}


@BATCH
@pytest.mark.parametrize("also", [[], [ASKED]], ids=["", "asked"])
def test_in_one_run(root: Path, also: list[dict[str, Any]], batch: bool) -> None:
    with pytest.MonkeyPatch.context() as patch:
        compile_store(root, Finds(OPEN, KEPT, *also), patch, batch=batch)
    assert not list((root / "raw" / "sessions").glob("*.md"))
    _nowhere(root, "zzsecret", "Neo Newcomer", "Clock Rule")


def test_a_statement_left_out_of_such_a_note(root: Path) -> None:
    with opened(root) as store:
        before = record_drop(store, **LEFT_OUT)
        note_gives_to_private_page(store, f"sessions/{FILE}")
        after = record_drop(store, **LEFT_OUT)
    assert (before.raw_ref, before.excerpt) == (f"sessions/{FILE}", "A part of it.")
    assert is_note_id(after.raw_ref) and "part" not in after.excerpt


def test_the_list_forgets_notes_that_are_gone(root: Path) -> None:
    with opened(root) as store:
        note_gives_to_private_page(store, f"sessions/{FILE}")
        (root / "raw" / "sessions" / FILE).unlink()
        assert gave_to_private_page(store, f"sessions/{FILE}")
        note_gives_to_private_page(store, "sessions/other.md")
        assert not gave_to_private_page(store, f"sessions/{FILE}")


@BATCH
@pytest.mark.parametrize("kept", [True, False], ids=["private page", "public page"])
def test_a_statement_the_policy_left_out(root: Path, kept: bool, batch: bool) -> None:
    schema = root / "wiki" / "_schema"
    schema.mkdir(exist_ok=True)
    (schema / "relevance-policy.md").write_text(
        "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n| never | concept | | |\n",
        encoding="utf-8",
    )
    left = {"name": "Brass key", "entity_type": "concept", "observations": "zzsecret", **SAID}
    with pytest.MonkeyPatch.context() as patch:
        compile_store(root, Finds(OPEN, left, *([KEPT] if kept else [])), patch, batch=batch)
    (row,) = _rows(root)
    assert row["stage"] == "other"
    assert is_note_id(row["raw_ref"]) == kept and ("zzsecret" in row["excerpt"]) != kept
    if kept:
        _nowhere(root, "zzsecret", "Neo Newcomer", "Clock Rule")


SENDER = "correspondent_email: cy@far.example.com\ncorrespondent_name: Cy Otherone\n"


# Only the live transport has the step of the sender.
@pytest.mark.parametrize(
    ("stop", "batch"),
    [(False, False), (False, True), (True, False)],
    ids=["one run", "one batch", "after a stop"],
)
def test_the_question_about_the_sender(root: Path, stop: bool, batch: bool) -> None:
    path = root / "raw" / "sessions" / FILE
    path.write_text(TEXT.replace("---\n\n", f"{SENDER}---\n\n"), encoding="utf-8")
    found = [OPEN, KEPT]
    if stop:  # before the step of the sender
        with pytest.MonkeyPatch.context() as patch, pytest.raises(Stopped):
            patch.setattr("athenaeum.tier0_marks.resolve_correspondent_page", _stop)
            compile_store(root, Finds(*found), patch, batch=batch)
        found = []
    with pytest.MonkeyPatch.context() as patch:
        compile_store(root, Finds(*found), patch, batch=batch)
    _nowhere(root, "zzsecret", "Neo Newcomer", "Clock Rule", "Cy Otherone")


@BATCH
@pytest.mark.parametrize("why", ["type", "field"])
@pytest.mark.parametrize("kind", ["order", "route"])
def test_a_refused_page_of_a_stricter_note(
    tmp_path: Path, monkeypatch: Any, kind: str, why: str, batch: bool
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    order = {
        "order": ["public", "internal", "personal"],
        "unlabelled": "internal",
        "private_part": {"store": "vault"},
    }
    settings = (
        config(labels=order)
        if kind == "order"
        else config(routes=[{"page_type": "principle", "to": ["vault"]}])
    )
    settings["storage"]["history"] = "git"
    settings["librarian"] = {"stuck_file_backoff_base_seconds": 0}
    root = seed(tmp_path / "k", settings)
    (root / ".gitignore").write_text("vault/\nraw/\n", encoding="utf-8")
    (root / "wiki" / "_schema").mkdir(exist_ok=True)
    if why == "field":
        (root / "wiki" / "_schema" / "field-constraints.md").write_text(
            "| Type | Field | Rule | Pattern |\n|---|---|---|---|\n"
            "| concept | body | deny-pattern | Text |\n",
            encoding="utf-8",
        )
    init_git_repo(root)
    says = "access: personal" if kind == "order" else "type: principle"
    (root / "raw" / "sessions" / FILE).write_text(
        f"---\n{says}\nname: Neo Newcomer\n---\n\nzzsecret about the boat.\n", encoding="utf-8"
    )
    made = {
        "name": "Boat thing",
        "entity_type": "concept",
        "observations": "zzsecret",
        "tags": [],
        "access": "personal",
    }
    for _ in range(2):
        with pytest.MonkeyPatch.context() as patch:
            if why == "type":  # an earlier step replaces a type the store does not know
                patch.setattr(
                    wiki_write_guard, "resolve_admitted_wiki_types", lambda *a, **k: {"x"}
                )
            compile_store(root, Finds(made), patch, batch=batch)
    _nowhere(root, "zzsecret", "Neo Newcomer")
    ledger = root / "wiki" / LEDGERS[why]
    # The batch transport checks no field constraints, and a note that gives a type kept
    # elsewhere is held before any page of another type is written.
    assert ledger.exists() == (kind == "order" and (why, batch) != ("field", True))
    if ledger.exists():
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        assert rows
        assert {is_note_id(row["name"]) for row in rows} == {True}
        assert {row["filename"] for row in rows} == {""}


LEDGERS = {"type": "_type_rejected.jsonl", "field": "_field_constraint_violations.jsonl"}


def _set(root: Path, **settings: Any) -> None:
    path = root / "athenaeum.yaml"
    config_ = yaml.safe_load(path.read_text(encoding="utf-8"))
    config_["librarian"].update(settings)
    path.write_text(yaml.safe_dump(config_), encoding="utf-8")


def _named_nowhere(root: Path) -> None:
    """The note waits in ``raw/``, and no list, folder or commit of the wiki has its name."""
    assert (root / "raw" / "sessions" / FILE).read_text(encoding="utf-8").endswith("clock.\n")
    _nowhere(root, "zzsecret", "Neo Newcomer", "Clock Rule")
    with opened(root) as store:
        assert gave_to_private_page(store, f"sessions/{FILE}")


@pytest.mark.parametrize("found", [[KEPT, OPEN], [KEPT, OPEN, ASKED]], ids=["", "asked"])
def test_a_note_that_reaches_its_limit_after_its_private_page(
    root: Path, found: list[dict[str, Any]]
) -> None:
    """Only the live transport has a limit of calls for one note. What was made before it is
    written, in the run that reaches it."""
    _set(root, raw_file_max_api_calls=2, quarantine_threshold=1, quarantine_max_attempts=1)
    for _ in range(3):
        with pytest.MonkeyPatch.context() as patch:
            compile_store(root, Finds(*found), patch)
        assert [p for p in (root / "vault").rglob("*.md") if "Clock Rule" in p.read_text("utf-8")]
        _named_nowhere(root)


@BATCH
def test_a_later_run_that_reaches_the_limit(root: Path, batch: bool) -> None:
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Stopped):
        patch.setattr(batch_mod if batch else librarian, "card_kept", _stop)
        compile_store(root, Finds(OPEN, KEPT), patch, batch=batch)
    _set(root, raw_file_max_api_calls=2, quarantine_threshold=1, quarantine_max_attempts=1)
    more = [{**OPEN, "name": f"Person {name}"} for name in ("Able", "Baker", "Chalk")]
    for _ in range(2):
        with pytest.MonkeyPatch.context() as patch:
            compile_store(root, Finds(*more), patch)
        _named_nowhere(root)


class Garbled(Finds):
    def respond(self, params: dict[str, Any]) -> str:
        return "[{"


@BATCH
def test_a_later_run_that_fails(root: Path, batch: bool) -> None:
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Stopped):
        patch.setattr(batch_mod if batch else librarian, "card_kept", _stop)
        compile_store(root, Finds(OPEN, KEPT), patch, batch=batch)
    for _ in range(4):
        with pytest.MonkeyPatch.context() as patch:
            # Each transport counts another kind of failure as a try of the note.
            model: Model = Finds({**OPEN, "name": "Person Able"})
            if batch:
                model = Garbled()
            else:
                patch.setattr(compile_file, "admit_page_write", lambda *a, **k: False)
            compile_store(root, model, patch, batch=batch)
        _named_nowhere(root)
    with opened(root) as store:  # the list of this machine has it
        assert load_stuck_ledger(store)[f"sessions/{FILE}"]["failures"] > 1


@pytest.mark.parametrize("made", ["private page", "public page"])
def test_an_open_note_over_its_limit_is_moved_as_before(root: Path, made: str) -> None:
    _set(root, raw_file_max_api_calls=2, quarantine_threshold=1, quarantine_max_attempts=1)
    found = [KEPT, OPEN] if made == "private page" else [OPEN, {**OPEN, "name": "Cy Otherone"}]
    for _ in range(2):
        with pytest.MonkeyPatch.context() as patch:
            compile_store(root, Finds(*found), patch)
    moved = [p for p in (root / "wiki" / "_quarantine").rglob("*.md")]
    assert bool(moved) == (made == "public page")
