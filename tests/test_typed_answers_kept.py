# SPDX-License-Identifier: Apache-2.0
"""An answer typed into the queue file is applied whole, or the question stays open."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.answer_ingest import ingest_answers
from athenaeum.answers import (
    join_question_blocks,
    parse_pending_questions_text,
    resolve_by_id,
    split_question_blocks,
)
from tests.store_support import open_test_store

HEADER = '## [2026-04-20] Entity: "{name}" (from sessions/{name}.md)\n'
FIELDS = (
    "**Conflict type**: principled\n"
    "**Description**: the page and the note disagree\n"
    "**Id salt**: abc123"
)
ZETA = HEADER.format(name="zeta") + "- [ ] Is zeta right?\n\n" + FIELDS


def _typed_above(answer: str, box: str = "x") -> str:
    """The answer directly under the checkbox, as `decisions answer` writes it."""
    return HEADER.format(name="acme") + f"- [{box}] Is acme right?\n\n{answer}\n\n{FIELDS}"


def _typed_below(answer: str) -> str:
    return HEADER.format(name="acme") + f"- [x] Is acme right?\n\n{FIELDS}\n\n{answer}"


def _queue(*blocks: str) -> str:
    return "# Pending Questions\n\n" + "\n\n---\n\n".join(blocks) + "\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for name in ("wiki", "raw/sessions"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "raw/sessions/acme.md").write_text("Acme is Series A.\n", encoding="utf-8")
    return tmp_path


def _ingest(root: Path, text: str) -> tuple[int, str, str, str]:
    """``(count, queue, archive, source note)`` after a pass over *text*."""
    queue = root / "wiki/_pending_questions.md"
    archive = root / "wiki/_pending_questions_archive.md"
    queue.write_bytes(text.encode("utf-8"))
    count = ingest_answers(queue, open_test_store(root), config={})
    return (
        count,
        queue.read_text(encoding="utf-8"),
        archive.read_text(encoding="utf-8") if archive.exists() else "",
        (root / "raw/sessions/acme.md").read_text(encoding="utf-8"),
    )


ANSWERS = {
    "rule": "FIRST part.\n\n---\n\nLAST part.",
    "two rules": "FIRST part.\n\n---\n---\n\nLAST part.",
    "heading first": "## Ruling\n\nFIRST part.\nLAST part.",
    "dated heading": "FIRST part.\n\n## [2026-12-28] call notes\n\nLAST part.",
    "rule then heading": "FIRST part.\n\n---\n\n## Why\n\nLAST part.",
    "closed fence": "FIRST part.\n\n```\n---\n## not a heading\n```\n\nLAST part.",
    "tilde fence": "FIRST part.\n\n~~~\n---\n## not a heading\n~~~\n\nLAST part.",
    "pasted header in a fence": "FIRST part.\n\n```\n"
    + HEADER.format(name="other")
    + "```\n\nLAST part.",
    "open fence": "FIRST part.\n\n```\n---\n## not a heading\nLAST part.",
}


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("answer", ANSWERS.values(), ids=ANSWERS)
def test_an_answer_under_the_checkbox_is_applied_whole(
    root: Path, answer: str, newline: str
) -> None:
    text = _queue(_typed_above(answer), ZETA).replace("\n", newline)

    count, queue, archive, note = _ingest(root, text)

    assert count == 1
    assert [q.entity for q in parse_pending_questions_text(queue)] == ["zeta"]
    assert split_question_blocks(queue) == [ZETA]
    for kept in answer.splitlines():
        assert kept in [line.removeprefix("> ") for line in note.splitlines()]
        assert kept in archive.splitlines()
    assert archive.count(FIELDS) == 1


def test_an_answer_with_a_rule_below_the_fields_is_applied_whole(root: Path) -> None:
    count, queue, archive, note = _ingest(root, _queue(_typed_below(ANSWERS["rule"]), ZETA))
    assert count == 1
    assert "LAST part." in note and "LAST part." in archive
    assert split_question_blocks(queue) == [ZETA]


def test_a_rule_under_the_answer_is_not_part_of_it(root: Path) -> None:
    _, _, _, note = _ingest(root, _queue(_typed_above("FIRST part.\n\n---"), ZETA))
    assert note.rstrip().endswith("> FIRST part.")


def test_the_question_id_does_not_change_when_a_heading_is_typed() -> None:
    plain, typed = (
        parse_pending_questions_text(_queue(_typed_above(answer)))[0].id
        for answer in ("yes", "## Ruling\n\nyes")
    )
    assert plain == typed


UNCLEAR = {
    "a pasted question header": _typed_above("FIRST\n\n" + HEADER.format(name="other") + "LAST"),
    "a source in the heading": _typed_below("FIRST\n\n## Quote (from Pat)\n\nLAST"),
    "heading over a checkbox below the fields": _typed_below("FIRST\n\n## Todo\n- [ ] LAST"),
    "heading after an answer below the fields": _typed_below("FIRST\n\n## Why\n\nLAST"),
    "the same with a rule": _typed_below("FIRST\n\n---\n\n## Why\n\nLAST"),
    "dated heading below the fields": _typed_below("FIRST\n\n## [2026-12-28] notes\n\nLAST"),
    "heading first below the fields": _typed_below("## Ruling\n\nFIRST LAST"),
    "heading over a checkbox": _typed_above("## Ruling\n\n- [x] FIRST LAST"),
}


@pytest.mark.parametrize("block", UNCLEAR.values(), ids=UNCLEAR)
def test_an_answer_with_an_unclear_end_leaves_the_question_open(root: Path, block: str) -> None:
    count, queue, archive, note = _ingest(root, _queue(block, ZETA))

    assert (count, archive) == (0, "")
    assert note == "Acme is Series A.\n"
    assert "**Write-back**: held — " in queue
    for line in filter(None, block.splitlines()):
        assert line in queue.splitlines()

    assert _ingest(root, queue)[:2] == (0, queue)  # and it stays as it is


def test_the_way_out_a_held_question_names_works(root: Path) -> None:
    _, queue, _, _ = _ingest(root, _queue(_typed_below("FIRST\n\n## Why\n\nLAST"), ZETA))
    count, queue, archive, note = _ingest(root, queue.replace("## Why", "\\## Why"))
    assert count == 1
    assert [line for line in note.splitlines() if line][-3:] == ["> FIRST", "## Why", "LAST"]
    assert split_question_blocks(queue) == [ZETA]


@pytest.mark.parametrize(
    "block",
    [*map(_typed_above, ANSWERS.values()), *UNCLEAR.values()],
    ids=[*ANSWERS, *UNCLEAR],
)
def test_a_rewrite_changes_nothing(block: str) -> None:
    blocks = split_question_blocks(_queue(block, ZETA))
    assert blocks[-1] == ZETA
    again = join_question_blocks(["# Pending Questions", *blocks])
    assert split_question_blocks(again) == blocks


def test_answering_another_question_keeps_a_half_typed_answer(root: Path) -> None:
    draft = _typed_above(ANSWERS["rule then heading"], box=" ")
    queue = root / "wiki/_pending_questions.md"
    queue.write_text(_queue(draft, ZETA), encoding="utf-8")
    zeta = parse_pending_questions_text(_queue(ZETA))[0]
    assert resolve_by_id(queue, zeta.id, "yes")["ok"]
    assert split_question_blocks(queue.read_text(encoding="utf-8"))[0] == draft


@pytest.mark.parametrize("divider", ["\n\n---\n\n", "\n\n", "\n---\n"])
def test_a_question_added_after_the_answer_is_its_own(divider: str) -> None:
    for answer in ANSWERS.values():
        text = "# Pending Questions\n\n" + _typed_below("x") + "\n" + answer.split("\n\n##")[0]
        entities = [q.entity for q in parse_pending_questions_text(text + divider + ZETA)]
        assert entities[-1] == "zeta"
        assert "acme" in entities


NEXT = {
    "no checkbox": HEADER.format(name="beta") + FIELDS,
    "text above the checkbox": HEADER.format(name="beta")
    + "typed\n- [x] Is beta right?\n\n"
    + FIELDS,
    "a fenced field": HEADER.format(name="beta")
    + FIELDS
    + "\n**Conflicting claims**:\n```\none\n```",
}


@pytest.mark.parametrize("divider", ["\n\n---\n\n", "\n\n"], ids=["divider", "none"])
@pytest.mark.parametrize("typed", [_typed_above, _typed_below], ids=["above", "below"])
@pytest.mark.parametrize("following", NEXT.values(), ids=NEXT)
def test_an_open_fence_ends_at_the_next_question(
    root: Path, following: str, typed, divider: str
) -> None:
    text = f"# Pending Questions\n\n{typed('FIRST' + chr(10) + '```' + chr(10) + 'LAST')}"
    count, queue, archive, note = _ingest(root, f"{text}{divider}{following}\n")
    assert count == 1
    assert "LAST" in note
    assert "beta" not in archive
    for line in filter(None, following.splitlines()):
        assert line in queue.splitlines()
