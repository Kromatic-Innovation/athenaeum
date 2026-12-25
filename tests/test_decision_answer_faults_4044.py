# SPDX-License-Identifier: Apache-2.0
"""Four faults in reading, applying and announcing decision answers (athenaeum#4044)."""
# ruff: noqa: F811 - tests take the imported ``kb`` fixture by name

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum import _cmd_pending, comparator_answers, storage
from athenaeum.answers import parse_pending_questions
from athenaeum.cli import main as cli_main
from athenaeum.comparator import CompareOutcome
from athenaeum.decision_digest import _headline, queue_digest
from tests.test_answer_rebinding_4194 import _file_answer, _only
from tests.test_comparator_question_answers import (
    _direction,
    _ingest,
    _meta,
    _pending,
    _raise,
    kb,  # noqa: F401 - fixture
)
from tests.test_ingest_answers_pass_4184 import CONFIG, _block, _seed
from tests.test_ingest_answers_pass_4184 import _pending as _queue

BAD_FILES = {
    "invalid utf-8": b"---\ndecision_id: abc\ndecision_type: question\nverdict: \xff\xfe\n---\n",
    "list-valued decision_type": (
        b"---\ndecision_id: abc\ndecision_type: [question]\nverdict: A\n---\n"
    ),
}


@pytest.mark.parametrize("content", BAD_FILES.values(), ids=BAD_FILES)
def test_one_bad_answer_file_does_not_stop_the_pass(
    kb: Path, capsys: pytest.CaptureFixture[str], content: bytes
) -> None:
    a, _b = _direction(kb)
    answers = kb / "raw" / "answers"
    answers.mkdir(parents=True, exist_ok=True)
    bad = answers / "20200101T000000Z-question-abc.md"
    bad.write_bytes(content)
    _file_answer(kb, _only(kb).id, "A")

    report = _ingest(kb, capsys)

    assert "malformed" in str(report)
    assert _meta(a)["refines"] == ["alpha-page"]
    assert bad.read_bytes() == content


def test_a_direction_answer_that_would_make_two_pages_refine_each_other_is_held(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _direction(kb)
    b.write_text(
        b.read_text(encoding="utf-8").replace("---\n", "---\nrefines:\n- zulu-page\n", 1),
        encoding="utf-8",
    )
    # Ask again about the pages as they now read.
    _ingest(kb, capsys)
    before = a.read_bytes(), b.read_bytes()
    _file_answer(kb, _only(kb).id, "A")

    _ingest(kb, capsys)

    assert (a.read_bytes(), b.read_bytes()) == before
    assert "already refines" in _pending(kb).read_text(encoding="utf-8")


def _page(wiki: Path, slug: str, name: str, body: str) -> Path:
    path = wiki / f"{slug}.md"
    path.write_text(f"---\nname: {name}\ntype: company\n---\n\n{body}\n", encoding="utf-8")
    return path


def _cli(capsys: pytest.CaptureFixture[str], kb: Path, sub: str, *extra: str) -> str:
    capsys.readouterr()
    cli_main(["decisions", sub, "--path", str(kb), *extra])
    out = capsys.readouterr()
    return out.out + out.err


def test_a_held_answer_is_announced_by_the_reply_next_and_the_headline(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _direction(kb)
    qid = _only(kb).id
    answer = ("--id", qid, "--type", "question", "--answer", '{"verdict": "maybe"}')

    reply = _cli(capsys, kb, "answer", *answer)
    _ingest(kb, capsys)

    assert "recorded: question marked answered" in reply
    assert "applied:" not in reply
    notice = "1 held answer needs a correction"
    assert notice in _cli(capsys, kb, "next")
    assert queue_digest(storage.facade_for(kb))["headline"].startswith(notice)
    again = _cli(capsys, kb, "answer", *answer)
    assert "already answered" in again
    assert str(_pending(kb)) in again


def test_a_headline_with_open_and_held_items_names_both() -> None:
    headline = _headline([{"type": "merge"}], 2)

    assert headline.startswith("1 decision needs you")
    assert "2 held answers need a correction" in headline


@pytest.mark.parametrize("unreadable", [False, True])
def test_two_renamed_links_share_one_reading_of_the_wiki(
    kb: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    unreadable: bool,
) -> None:
    wiki = kb / "wiki"
    _page(wiki, "alpha", "Acme", "The Texas one.")
    if unreadable:
        (wiki / "broken.md").write_bytes(b"---\nname: broken\n---\n\n\xff\xfe\n")
    pairs = [
        (_page(wiki, f"c{n}", f"c{n}", "Works at [[alpha]]."), _page(wiki, f"d{n}", f"d{n}", "D."))
        for n in (1, 2)
    ]
    for general, specific in pairs:
        _raise(kb, general, specific, CompareOutcome(verdict="specialization", separator=["scope"]))
    for general, _specific in pairs:
        general.write_text(
            general.read_text(encoding="utf-8").replace("[[alpha]]", "[[acme]]"), encoding="utf-8"
        )
    for question in parse_pending_questions(_pending(kb)):
        _file_answer(kb, question.id, "A")
    builds: list[Path] = []
    real = comparator_answers._link_owners
    monkeypatch.setattr(
        comparator_answers,
        "_link_owners",
        lambda path: builds.append(path) or real(path),
    )

    _ingest(kb, capsys)

    assert len(builds) == 1
    for general, specific in pairs:
        assert _meta(general)["refines"] == [specific.stem]


NAMESAKES = {
    "not utf-8": ("other", b"---\nname: Acme\n---\n\n\xff\xfe\n"),
    "broken yaml": ("other", b"---\nname: Acme\ntags: [\n---\n\nB.\n"),
    "broken yaml, alias": ("other", b"---\nname: B\naliases:\n- Acme\nt: [\n---\n"),
    "no permission": ("acme", None),
}


@pytest.mark.parametrize("namesake", NAMESAKES)
def test_an_unreadable_page_that_could_be_a_namesake_holds_the_answer(
    kb: Path, capsys: pytest.CaptureFixture[str], namesake: str
) -> None:
    wiki = kb / "wiki"
    _page(wiki, "alpha", "Acme", "The Texas one.")
    general = _page(wiki, "c1", "c1", "Works at [[alpha]].")
    specific = _page(wiki, "d1", "d1", "D.")
    _raise(kb, general, specific, CompareOutcome(verdict="specialization", separator=["scope"]))
    general.write_text(
        general.read_text(encoding="utf-8").replace("[[alpha]]", "[[acme]]"), encoding="utf-8"
    )
    stem, content = NAMESAKES[namesake]
    other = wiki / f"{stem}.md"
    other.write_bytes(content or b"---\nname: B\n---\n")
    if content is None:
        other.chmod(0)
    _file_answer(kb, _only(kb).id, "A")
    before = general.read_bytes()

    try:
        _ingest(kb, capsys)
    finally:
        other.chmod(0o644)

    assert general.read_bytes() == before
    assert f"{stem}.md" in _pending(kb).read_text(encoding="utf-8")


def test_an_applied_field_correction_drops_the_link_owner_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "knowledge"
    wiki = _seed(root, pages=2)
    _queue(wiki, [_block(1, {"uid": "p1"})])
    (root / "athenaeum.yaml").write_text(json.dumps(CONFIG), encoding="utf-8")
    dropped: list[int] = []
    monkeypatch.setattr(
        _cmd_pending._FoldPageLookup, "forget_owners", lambda self: dropped.append(1)
    )

    cli_main(["ingest-answers", "--path", str(root)])

    assert dropped == [1]
