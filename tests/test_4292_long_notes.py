# SPDX-License-Identifier: Apache-2.0
"""A fact far down a long note reaches the page it names (athenaeum#4292)."""

from __future__ import annotations

import functools
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import search, tiers
from athenaeum.librarian import run
from athenaeum.models import EntityAction
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _seed_root,
    _store_over,
)

_FACT = "Zenith Widget moved its roadmap review to Thursdays."
_FILLER = "\n\n".join(f"Paragraph {i} about other things entirely. " * 4 for i in range(60))


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(search, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(search, "_EF_LOADED", True)


def _merge_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, note: str, batch: bool
) -> tuple[list[str], Path]:
    root = _seed_root(tmp_path, "kb", [note])
    (root / "wiki" / "zen.md").write_text(
        "---\nuid: zen00001\ntype: company\nname: Zenith Widget\naccess: internal\n---\n\n"
        "Original body line.\n"
    )
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        content = params["messages"][0]["content"]
        if "## Existing page content" in content:
            asked.append(content)
            return '{"ops": [{"op": "append_section", "text": "Merged."}]}'
        return "[]"

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    store = _store_over(root)
    assert run(raw_store=store, wiki_store=store, store=store, batch_mode=batch) == 0
    return asked, root


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_fact_at_character_five_thousand_reaches_the_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = "Zenith Widget weekly notes.\n\n" + _FILLER + "\n\n" + _FACT + "\n"
    assert note.index(_FACT) > 5000 and len(note) > tiers.NOTE_EXCERPT_CHARS

    asked, _root = _merge_requests(tmp_path, monkeypatch, note, batch)

    assert len(asked) == 1
    assert _FACT in asked[0]
    assert len(asked[0]) < tiers.NOTE_EXCERPT_CHARS + 3000


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_passages_that_do_not_fit_are_put_in_a_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    mentions = "\n\n".join(f"Zenith Widget item {i}. " + "detail " * 60 for i in range(40))

    _asked, root = _merge_requests(tmp_path, monkeypatch, mentions + "\n", batch)

    question = (root / "wiki" / "_pending_questions.md").read_text()
    assert "Zenith Widget item 39." in question
    assert "writes nothing to a page" in question


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_short_note_is_sent_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = "Zenith Widget note. " + "x" * 1900 + " the end.\n"

    asked, root = _merge_requests(tmp_path, monkeypatch, note, batch)

    assert note.strip() in asked[0]
    assert not (root / "wiki" / "_pending_questions.md").exists()


def _filler(count: int) -> list[str]:
    return [f"filler {i} " * 40 for i in range(count)]


def test_an_excerpt_keeps_the_start_and_fills_outward_from_the_passage() -> None:
    blocks = ["Start of the note.", *_filler(60)]
    blocks[40] = "Zenith Widget is here."
    content = "\n\n".join(blocks)

    excerpt, left = tiers.note_excerpt(content, "zenith widget")

    assert excerpt.startswith(content[:2000])
    assert blocks[39].strip() in excerpt and blocks[41].strip() in excerpt
    assert blocks[36].strip() in excerpt and blocks[25].strip() not in excerpt
    assert tiers.NOTE_EXCERPT_CHARS - 600 < len(excerpt) <= tiers.NOTE_EXCERPT_CHARS + 100
    assert left == []


def test_a_fact_near_the_start_of_a_long_note_is_always_sent() -> None:
    content = "Title\n\n" + "The fee is 1250000 a year.\n\n" + "\n\n".join(_filler(20))

    excerpt, _left = tiers.note_excerpt(content, "zenith widget")

    assert "The fee is 1250000 a year." in excerpt
    assert len(excerpt) > 5000


def test_a_long_paragraph_is_cut_between_words_and_shown_as_it_is() -> None:
    paragraph = "1250000 " * 1500 + "Zenith\nWidget signed. " + "9876543 " * 100
    content = paragraph + "\n\n" + "\n\n".join(_filler(5))

    excerpt, _left = tiers.note_excerpt(content, "Zenith Widget")

    assert "Zenith\nWidget signed." in excerpt
    assert set(re.findall(r"\d{4,}", excerpt)) == {"1250000", "9876543"}
    body = excerpt.replace("[...]", "")
    assert "1250000 1250000 1250000" in body and "125\n" not in body


def test_a_heading_that_names_the_page_brings_its_section() -> None:
    content = "\n\n".join(
        [*_filler(30), "## Zenith Widget", "Fee agreed.", "Start in May.", "## Other", *_filler(30)]
    )

    excerpt, _left = tiers.note_excerpt(content, "Zenith Widget")

    assert "Fee agreed." in excerpt and "Start in May." in excerpt


@pytest.mark.parametrize("first", ["Robert", ""], ids=["unique", "shared-or-not-a-person"])
def test_a_first_name_counts_after_the_full_name(first: str) -> None:
    sales = "Robert now leads sales. " + "and more " * 90
    blocks = [*_filler(8), "Robert Keel joined.", *_filler(30), sales,
              *_filler(30)]
    content = "\n\n".join(blocks)

    excerpt, _left = tiers.note_excerpt(content, "Robert Keel", first_name=first)

    assert ("Robert now leads sales." in excerpt) == bool(first)


def test_one_question_for_a_note_carries_each_passage_once() -> None:
    action = functools.partial(
        EntityAction, kind="update", entity_type="", tags=[], access="", observations=""
    )
    actions = [action(name="alpha co", existing_uid="a"), action(name="beta co", existing_uid="b")]
    left = {"alpha co": [(10, "Alpha Co and Beta Co met.")],
            "beta co": [(10, "Alpha Co and Beta Co met."), (90, "Beta Co left.")]}

    (question,) = tiers.left_out_escalations(actions, left, "s/a.md")

    assert question.description.count("Alpha Co and Beta Co met.") == 1
    assert "alpha co, beta co" in question.description
    assert "Beta Co left." in question.description
    assert tiers.left_out_escalations(actions, {}, "s/a.md") == []


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_note_up_to_the_limit_is_sent_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = "Zenith Widget note.\n\n" + "detail words " * 300 + "\n\nThe very last fact.\n"
    assert 2000 < len(note) <= tiers.NOTE_EXCERPT_CHARS

    asked, _root = _merge_requests(tmp_path, monkeypatch, note, batch)

    assert note.strip() in asked[0]


def test_an_empty_claim_about_a_person_is_asked_with_the_note() -> None:
    stats = tiers.Tier2ParseStats()
    tiers.parse_tier2_entities(
        json.dumps([{"candidate_uid": "p1", "observations": ""}]),
        "sessions/a.md",
        ["person"],
        [],
        ["internal"],
        stats=stats,
        person_candidates=[{"uid": "p1", "name": "Alex Widget"}],
    )
    ((name, text, why),) = stats.unwritten

    question = tiers.unwritten_claim_escalation(name, "s/a.md", why, text or "The whole note.")

    assert question.description.endswith("The whole note.")



def _whole_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: Any, batch: bool, runs: int = 1
) -> tuple[Path, list[str]]:
    root = _seed_root(tmp_path, "kb", ["Kestrel Forge signed the deal. Last words of it.\n"])
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        content = params["messages"][0]["content"]
        asked.append(content)
        return answers(content)

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    store = _store_over(root)
    for _run_number in range(runs):
        run(raw_store=store, wiki_store=store, store=store, batch_mode=batch)
    return root, asked


def _raws(root: Path) -> list[Path]:
    return list((root / "raw" / "sessions").glob("*.md"))


def _questions(root: Path) -> str:
    path = root / "wiki" / "_pending_questions.md"
    return path.read_text() if path.exists() else ""


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_an_unreadable_classification_keeps_the_note_and_is_not_paid_for_for_ever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root, asked = _whole_run(tmp_path, monkeypatch, lambda _c: "not json at all", batch, runs=1)
    assert _raws(root)
    store = _store_over(root)
    before = len(asked)
    for _again in range(8):
        run(raw_store=store, wiki_store=store, store=store, batch_mode=batch)

    assert _raws(root)
    # Backed off: eight more runs straight after do not each pay again.
    assert len(asked) - before < 8


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_create_that_is_only_planning_text_raises_a_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    def answers(content: str) -> str:
        if "## Entity to create" in content:
            return "I'll think about this some more."
        return json.dumps(
            [{"name": "Kestrel Forge", "entity_type": "company", "tags": [],
              "access": "internal", "observations": "Signed the deal."}]
        )

    root, _asked = _whole_run(tmp_path, monkeypatch, answers, batch)

    assert "Signed the deal." in _questions(root)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_an_item_without_a_name_raises_a_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    answer = json.dumps([{"entity_type": "company", "observations": "Signed the deal."}])

    root, _asked = _whole_run(tmp_path, monkeypatch, lambda _c: answer, batch)

    assert "Signed the deal." in _questions(root)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_nothing_to_say_raises_no_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root, _asked = _whole_run(tmp_path, monkeypatch, lambda _c: "[]", batch)

    assert not _raws(root)
    assert _questions(root) == ""


@pytest.mark.parametrize(
    ("item", "said"),
    [
        ({"candidate_uid": "nobody", "observations": "claim one"}, "claim one"),
        ({"candidate_uid": "p1", "observations": ""}, ""),
        ({"name": "Alex Widget", "observations": "claim two"}, "claim two"),
    ],
    ids=["unknown-id", "empty-claim", "name-for-id"],
)
def test_a_dropped_person_hint_is_reported(item: dict[str, str], said: str) -> None:
    stats = tiers.Tier2ParseStats()

    tiers.parse_tier2_entities(
        json.dumps([item]),
        "sessions/a.md",
        ["person"],
        [],
        ["internal"],
        stats=stats,
        person_candidates=[{"uid": "p1", "name": "Alex Widget"}],
    )

    assert [text for _name, text, _why in stats.unwritten] == [said]


def test_a_question_cuts_long_text_and_names_the_note() -> None:
    assert tiers.parked("short", "s/a.md") == "short"
    long = "x" * (tiers.MAX_PARKED_OBSERVATION_CHARS + 5)

    carried = tiers.parked(long, "s/a.md")

    assert carried.endswith("[cut here; the whole note was raw/s/a.md]")
    assert carried.count("x") == tiers.MAX_PARKED_OBSERVATION_CHARS


def test_later_mentions_come_before_the_rest_of_a_named_section() -> None:
    content = "\n\n".join(
        [*_filler(8), "# Zenith Widget", *_filler(20), "# Other", *_filler(10),
         "Zenith Widget closes in May."]
    )

    excerpt, left = tiers.note_excerpt(content, "Zenith Widget")

    assert "Zenith Widget closes in May." in excerpt
    assert not any("closes in May" in text for _at, text in left)


def test_the_passage_after_a_mention_is_taken_before_the_one_in_front() -> None:
    assert tiers._nearest_first(7, [3]) == [3, 4, 2, 5, 1, 6, 0]


def test_a_run_without_spaces_is_cut_so_the_merge_is_given_all_it_is_shown() -> None:
    content = "Zenith Widget " + "x" * 30_000 + " Zenith Widget end."

    excerpt, _left = tiers.note_excerpt(content, "Zenith Widget")

    assert len(excerpt) <= tiers.NOTE_EXCERPT_CHARS + 100
    assert "Zenith Widget end." in excerpt


def test_a_very_long_note_of_short_lines_is_cut_quickly() -> None:
    content = "\n\n".join(f"Zenith Widget {i}" for i in range(12_000))
    began = time.monotonic()

    tiers.note_excerpt(content, "Zenith Widget")

    assert time.monotonic() - began < 5


def test_a_first_name_with_another_surname_is_another_person() -> None:
    other = "Robert Jones resigned. " + "and more " * 90
    content = "\n\n".join([*_filler(8), "Robert Keel joined.", *_filler(30), other,
                            *_filler(30)])
    pieces = tiers._note_pieces(content)

    mentions, _sections = tiers._naming_pieces(content, pieces, "Robert Keel", "Robert")

    assert len(mentions) == 1
