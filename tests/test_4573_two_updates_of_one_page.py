# SPDX-License-Identifier: Apache-2.0
"""A note that updates one page more than once loses none of it (athenaeum#4573)."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch, compile_file, librarian
from athenaeum.librarian import run
from athenaeum.models import TokenUsage, parse_frontmatter
from athenaeum.tiers import put_update
from tests import test_batch_deadline_4159 as late
from tests.test_batch_mode import (  # noqa: F401 - the fixture is used by name
    DEFAULT_CLASSIFY_MODEL,
    _clean_env,
    _FakeClient,
    _open_stores,
    _patch_uids,
    _seed_root,
    _store_over,
)

NORTH, BOATS = "Sails north.", "Paints boats."


class Corpus:
    """The page ``Acme Corp`` with an alias, one note, and a model that says *found* of it."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool) -> None:
        self.monkeypatch, self.batch = monkeypatch, batch
        self.root = _seed_root(tmp_path, "root", ["placeholder"], with_acme=True)
        self.page = self.root / "wiki" / "acme1234-acme-corp.md"
        text = self.page.read_text().replace(
            "name: Acme Corp\n", "name: Acme Corp\naliases:\n- Acme Limited\n"
        )
        self.page.write_text(text)
        self.settings("")
        self.found: list[tuple[str, str]] = []
        #: What a merge answers instead of adding its text, by a part of the observation.
        self.answers: dict[str, str] = {}
        self.merges: list[str] = []
        _clean_env(monkeypatch)
        _patch_uids(monkeypatch)
        monkeypatch.setattr(librarian, "NAME_MODEL_WAITS", 0)
        client = _FakeClient(self._say, allow_sync=True)
        monkeypatch.setattr("anthropic.Anthropic", lambda **_kwargs: client)

    def settings(self, more: str) -> None:
        (self.root / "athenaeum.yaml").write_text(
            "librarian:\n  stuck_file_threshold: 99\n  stuck_file_backoff_base_seconds: 0\n"
            + more
        )

    def _say(self, params: dict[str, Any]) -> str:
        said = params["messages"][0]["content"]
        if params["model"] == DEFAULT_CLASSIFY_MODEL:
            same = {"entity_type": "company", "tags": [], "access": "internal"}
            return json.dumps([{"name": n, "observations": o, **same} for n, o in self.found])
        if "## Existing page content" not in said:
            return "# New\n\nFacts about it.\n\n[^1]: src"
        self.merges.append(said)
        new = said.split("## New observation", 1)[1]
        for part, answer in self.answers.items():
            if part in new:
                return answer
        facts = [fact for fact in (NORTH, BOATS) if fact.rstrip(".").lower() in new.lower()]
        return json.dumps({"ops": [{"op": "append_section", "text": " ".join(facts)}]})

    def note(self, text: str) -> None:
        [path] = self.notes()
        path.write_text(text)

    def notes(self) -> list[Path]:
        return sorted((self.root / "raw").rglob("*.md"))

    def run(self) -> int:
        return run(_store_over(self.root), batch_mode=self.batch)

    def count(self, text: str) -> int:
        return self.page.read_text().count(text)


@pytest.fixture(params=[True, False], ids=["batch", "live"])
def corpus(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Corpus:
    return Corpus(tmp_path, monkeypatch, request.param)


@pytest.mark.parametrize(
    "note, found",
    [
        ("The firm did two things.\n", [("Acme Corp", NORTH), ("Acme Limited", BOATS)]),
        ("Acme Corp sails north.\n", [("Acme Corp", BOATS)]),
        ("Acme Corp sails north.\n", [("Acme Limited", BOATS)]),
    ],
    ids=["two items", "name and item", "name and alias item"],
)
def test_the_text_of_both_updates_arrives(
    corpus: Corpus, note: str, found: list[tuple[str, str]]
) -> None:
    corpus.note(note)
    corpus.found = found
    assert corpus.run() == 0
    assert len(corpus.merges) == 2
    assert [corpus.count(NORTH), corpus.count(BOATS)] == [1, 1]
    assert corpus.count("Original body line.") == 1
    assert not corpus.notes()


TWO_ITEMS = [("Acme Corp", NORTH), ("Acme Limited", BOATS)]


@pytest.mark.parametrize(
    "note, found",
    [
        ("Acme Corp sails north.\n", [("Acme Corp", NORTH)]),
        ("The firm sails north.\n", [("Acme Corp", NORTH), ("Acme Limited", NORTH)]),
    ],
    ids=["name and item", "two items"],
)
def test_one_statement_that_comes_twice_is_one_line(
    corpus: Corpus, note: str, found: list[tuple[str, str]]
) -> None:
    """The model is told to add what it said before, and says it again."""
    corpus.note(note)
    corpus.found = found
    assert corpus.run() == 0
    assert len(corpus.merges) == 2
    assert corpus.count(NORTH) == 1
    assert not corpus.notes()


PAID = "- Paid 100 euro."


@pytest.mark.parametrize("over", ["## ", "- "], ids=["headings", "list items"])
def test_one_line_under_two_years_is_there_twice(corpus: Corpus, over: str) -> None:
    """The page has both years before the note, so that line is all that each update adds."""
    with corpus.page.open("a") as page:
        page.write(f"\n{over}2024\n{over}2025\n")
    line = PAID if over == "## " else f"  {PAID}"

    def under(year: int) -> str:
        op = {"op": "insert_after", "anchor": f"{over}{year}", "text": f"\n{line}"}
        return json.dumps({"ops": [op]})

    corpus.found = TWO_ITEMS
    corpus.answers = {"north": under(2024), "boats": under(2025)}
    assert corpus.run() == 0
    assert f"{over}2024\n{line}\n{over}2025\n{line}\n" in corpus.page.read_text()
    assert not corpus.notes()


def test_an_update_that_is_left_out_is_logged(
    corpus: Corpus, caplog: pytest.LogCaptureFixture
) -> None:
    corpus.found = [("Acme Corp", NORTH), ("Acme Limited", NORTH)]
    with caplog.at_level("INFO"):
        assert corpus.run() == 0
    [line] = [r.getMessage() for r in caplog.records if "Left out: an update" in r.getMessage()]
    assert "acme1234" in line and "Acme" not in line and "ails" not in line


FOOT = "\n[^1]: a\n"
YEARS = f"## 2024\n\n{PAID}\n\n## 2025\n\nOpen.\n"


@pytest.mark.parametrize(
    ("page", "first", "second", "kept"),
    [
        ("Old.\n", "Old.\n\nSails[^1].\n" + FOOT,
         "Old.\n\nSails[^1].\n\nSails[^2].\n" + FOOT + "[^2]: a\n", False),
        ("Old.\n", "Old.\n\nSails.\n", "Old.\n\nSails.\n\nSails.\n\nRows.\n", True),
        ("Old.\n", "Old.\n\nSails.\n", "Sails.\n\nSails.\n", True),
        ("Old.\n", "Old.\n\nSails.\n", "Old.\n", True),
        ("Old.\n", "Old.\n\nSails[^1].\n" + FOOT,
         "Old.\n\nSails[^1].\n\nSails[^2].\n" + FOOT + "[^2]: Ada said so\n", True),
        ("Old.\n", "Old.\n\nSails.\nRows.\n", "Old.\n\nSails.\nRows.\n\nSails.\n", True),
        ("## 2025\n\nOpen.\n", YEARS, f"{YEARS}{PAID}\n", True),
        (f"## Log\n\n{PAID}\n", f"## Log\n\n{PAID}\n- Rows.\n",
         f"## Log\n\n{PAID}\n- Rows.\n{PAID}\n", True),
        ("- North\n- South\n", f"- North\n  {PAID}\n- South\n",
         f"- North\n  {PAID}\n- South\n  {PAID}\n", True),
        ("**2024**\n\n**2025**\n", f"**2024**\n\n{PAID}\n\n**2025**\n",
         f"**2024**\n\n{PAID}\n\n**2025**\n\n{PAID}\n", True),
        ("In 2024:\n\nIn 2025:\n", "In 2024:\nSails.\n\nIn 2025:\n",
         "In 2024:\nSails.\n\nIn 2025:\nSails.\n", True),
        ("| 2024 |\n|---|\n\n| 2025 |\n|---|\n", "| 2024 |\n|---|\n| x |\n\n| 2025 |\n|---|\n",
         "| 2024 |\n|---|\n| x |\n\n| 2025 |\n|---|\n| x |\n", True),
        ("2024\n----\n\n2025\n----\n", "2024\n----\nSails.\n\n2025\n----\n",
         "2024\n----\nSails.\n\n2025\n----\nSails.\n", True),
    ],
    ids=[
        "said again", "with something new", "something taken away", "only taken away",
        "another footnote", "a part of it", "another heading", "a line from before the note",
        "another list item", "another bold label", "another label", "another table",
        "another underlined heading",
    ],
)  # fmt: skip
def test_an_update_counts_unless_it_is_the_same_in_the_same_place(
    tmp_path: Path, page: str, first: str, second: str, kept: bool
) -> None:
    head, path = "---\nname: Acme Corp\n---\n\n", tmp_path / "acme.md"
    path.write_text(head + page)
    updates = [(path, head + first)]
    put_update(updates, ["acme1234"], path, head + second, "acme1234")
    assert updates == [(path, head + (second if kept else first))]


def test_the_second_update_sees_what_the_first_one_made(corpus: Corpus) -> None:
    corpus.found = TWO_ITEMS
    assert corpus.run() == 0
    assert [NORTH in asked.split("## New observation")[0] for asked in corpus.merges] == [
        False,
        True,
    ]


@pytest.mark.parametrize("first", [True, False], ids=["first asks", "second asks"])
def test_one_update_ends_in_a_question(corpus: Corpus, first: bool) -> None:
    corpus.found = TWO_ITEMS
    asks, stays = (NORTH, BOATS) if first else (BOATS, NORTH)
    corpus.answers = {asks: "ESCALATE: principled conflict about the firm"}
    assert corpus.run() == 0
    assert [corpus.count(stays), corpus.count(asks)] == [1, 0]
    queue = (corpus.root / "wiki" / "_pending_questions.md").read_text()
    assert queue.count("- [ ]") == 1
    assert asks in queue


def test_a_page_that_would_be_cut_is_left_and_the_whole_note_is_asked_about(
    corpus: Corpus,
) -> None:
    long = "The firm has been on the quay for many years and is known to all. " * 30
    corpus.page.write_text(corpus.page.read_text().replace("Original body line.", long.strip()))
    before = corpus.page.read_bytes()
    corpus.note("Of the firm: it sails north and it paints boats.\n")
    corpus.found = TWO_ITEMS
    cut = {"ops": [{"op": "replace", "anchor": long.strip(), "text": "Gone."}]}
    corpus.answers = {BOATS: json.dumps(cut)}
    assert corpus.run() == 0
    assert corpus.page.read_bytes() == before
    queue = (corpus.root / "wiki" / "_pending_questions.md").read_text()
    assert queue.count("- [ ]") == 1
    assert "it sails north and it paints boats" in queue


def test_a_refused_page_gets_both_when_the_note_is_tried_again(
    corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus.found = TWO_ITEMS
    before = corpus.page.read_bytes()
    where = batch if corpus.batch else compile_file
    with monkeypatch.context() as patch:
        patch.setattr(where, "admit_page_write", lambda *_a, **_k: False)
        corpus.run()
    assert corpus.page.read_bytes() == before
    assert len(corpus.notes()) == 1
    assert corpus.run() == 0
    assert [corpus.count(NORTH), corpus.count(BOATS)] == [1, 1]
    assert not corpus.notes()


def test_a_note_tried_again_adds_neither_twice(
    corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus.found = TWO_ITEMS
    where = batch if corpus.batch else librarian
    for _ in range(2):
        with monkeypatch.context() as patch:
            patch.setattr(where, "card_kept", lambda *_a, **_k: False)
            assert corpus.run() == 1
        assert [corpus.count(NORTH), corpus.count(BOATS)] == [1, 1]
    assert corpus.run() == 0
    assert [corpus.count(NORTH), corpus.count(BOATS)] == [1, 1]
    assert not corpus.notes()


def test_a_page_is_not_written_with_half_of_what_a_note_has_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Live: the limit for one note trips between its two updates of a page. With the first
    alone on the page, the second would be taken for done when the note is tried again."""
    corpus = Corpus(tmp_path, monkeypatch, batch=False)
    corpus.found = TWO_ITEMS
    before = corpus.page.read_bytes()
    corpus.settings("  raw_file_max_api_calls: 1\n")
    with caplog.at_level(logging.WARNING):
        corpus.run()
    assert len(corpus.merges) == 1
    assert corpus.page.read_bytes() == before
    assert len(corpus.notes()) == 1
    assert f"Not written: {corpus.page.name}" in caplog.text
    assert "reason=llm_calls-over-bound" in caplog.text
    waits = corpus.root / "wiki" / "_quarantine_candidates.json"
    assert json.loads(waits.read_text())["files"]

    corpus.settings("")
    waits.unlink()
    assert corpus.run() == 0
    assert [corpus.count(NORTH), corpus.count(BOATS)] == [1, 1]
    assert not corpus.notes()


def test_a_note_that_keeps_reaching_its_limit_is_set_aside_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is not lost after the last try either: the note itself is in quarantine."""
    corpus = Corpus(tmp_path, monkeypatch, batch=False)
    corpus.found = TWO_ITEMS
    corpus.settings("  raw_file_max_api_calls: 1\n")
    monkeypatch.setenv("ATHENAEUM_QUARANTINE_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("ATHENAEUM_QUARANTINE_RETRY_DELAYS_DAYS", "0")
    monkeypatch.setenv("ATHENAEUM_QUARANTINE_BOUND_RELAX_FACTOR", "1.0")
    text = corpus.notes()[0].read_text()
    before = corpus.page.read_bytes()
    corpus.run()
    assert len(corpus.notes()) == 1
    corpus.run()
    assert corpus.page.read_bytes() == before
    assert not corpus.notes()
    [kept] = (corpus.root / "wiki" / "_quarantine").rglob("*.md")
    assert text in kept.read_text()


def test_a_batch_an_earlier_version_sent_with_both_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any
) -> None:
    """Such a batch holds two merges made from the same old page. It is collected now."""
    corpus = Corpus(tmp_path, monkeypatch, batch=True)
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    other = corpus.page.with_name("bolt5678-bolt-works.md")
    other.write_text(
        corpus.page.read_text()
        .replace("acme1234", "bolt5678")
        .replace("Acme Corp", "Bolt Works")
        .replace("Acme Limited", "Bolt Limited")
    )
    corpus.found = [("Acme Corp", NORTH), ("Bolt Works", BOATS)]
    client = _FakeClient(corpus._say, allow_sync=False)
    create = client.batches.create

    def the_second_batch_does_not_end(**kwargs: Any) -> Any:
        client.batches._never_end = len(client.batches.submitted) == 1
        return create(**kwargs)

    monkeypatch.setattr(client.batches, "create", the_second_batch_does_not_end)
    sent = late._apply(
        corpus.root, client, TokenUsage(), content_reader, deadline=time.monotonic() + 1
    )
    assert len(sent.in_flight_refs) == 1
    handles = cache / "pending_batches.json"
    text = handles.read_text()
    assert str(other) in text
    handles.write_text(text.replace(str(other), str(corpus.page)).replace("bolt5678", "acme1234"))

    client.batches._never_end = False
    late._collect(corpus.root, client, TokenUsage(), content_reader)
    assert [corpus.count(NORTH), corpus.count(BOATS)] == [1, 1]
    assert not corpus.notes()


#: Where ``log_demote`` moves the page (athenaeum#4594).
LOG = Path("logs") / "oversize-wiki-pages" / "acme1234-acme-corp.md"


def _demote_above(corpus: Corpus, more: int) -> None:
    """The limit is *more* characters above the length of the page's text."""
    body = parse_frontmatter(corpus.page.read_text())[1]
    corpus.settings(
        "  oversize_page_action: log_demote\n  preserved_log_dir: logs\n"
        f"  page_size_threshold_chars: {len(body) + more}\n"
    )


def _questions(corpus: Corpus) -> str:
    path = corpus.root / "wiki" / "_pending_questions.md"
    return path.read_text() if path.exists() else ""


def test_the_page_is_in_one_place_with_both_updates(corpus: Corpus) -> None:
    _demote_above(corpus, 5)
    corpus.found = TWO_ITEMS
    assert corpus.run() == 0
    assert not (corpus.root / LOG).exists()
    assert [corpus.count(NORTH), corpus.count(BOATS)] == [1, 1]
    assert corpus.count("needs_split: true") == 1
    assert "demoted to a log" not in _questions(corpus)
    assert not corpus.notes()


def test_the_next_note_moves_the_page_with_both_updates(corpus: Corpus) -> None:
    _demote_above(corpus, 5)
    [note] = corpus.notes()
    corpus.found = TWO_ITEMS
    assert corpus.run() == 0
    note.write_text("The firm sails north again.\n")
    corpus.found = [("Acme Corp", "Hires a cook.")]
    assert corpus.run() == 0
    assert not corpus.page.exists()
    logged = (corpus.root / LOG).read_text()
    assert NORTH in logged and BOATS in logged
    assert "Hires a cook." in _questions(corpus)


def test_a_page_over_the_limit_before_the_note_is_moved(corpus: Corpus) -> None:
    _demote_above(corpus, -1)
    before = corpus.page.read_bytes()
    corpus.found = [("Acme Limited", NORTH)]
    assert corpus.run() == 0
    assert not corpus.page.exists()
    assert (corpus.root / LOG).read_bytes() == before
    queue = _questions(corpus)
    assert "demoted to a log" in queue and NORTH in queue
    assert not corpus.merges
    assert not corpus.notes()
