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
from athenaeum.librarian import _run_correction_phase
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
from tests.test_librarian_corrections import _batch, _make_ctx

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
    path = _pending(kb)
    marked = "**Superseded answer**: x -- not applied: not one of the accepted words\n"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("**Conflict type**", marked + "**Conflict type**", 1), "utf-8")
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


DAMAGED = {
    "quoted comma": b'---\nname: "Acme, Inc"\n---\n\xff\n',
    "plain comma": b"---\nname: Acme, Inc\nt: [\n---\n",
    "folded name": b"---\nname: >-\n  Acme, Inc\n---\n\xff\n",
    "quoted alias list": b'---\nname: B\naliases: [Foo, "Acme, Inc"]\n---\n\xff\n',
    "utf-16": "---\nname: Acme, Inc\n---\n".encode("utf-16"),
    "no name to read": b"---\nt: [\n---\n",
    "quoted alias key": b'---\nname: B\n"aliases": ["Acme, Inc"]\n---\n\xff\n',
    "no permission": None,
}


def _asked_about_a_renamed_link(kb: Path, link: str = "acme-inc") -> Path:
    wiki = kb / "wiki"
    _page(wiki, "alpha", "Acme, Inc", "The Texas one.")
    general = _page(wiki, "c1", "c1", "Works at [[alpha]].")
    specific = _page(wiki, "d1", "d1", "D.")
    _raise(kb, general, specific, CompareOutcome(verdict="specialization", separator=["scope"]))
    general.write_text(
        general.read_text(encoding="utf-8").replace("[[alpha]]", f"[[{link}]]"), encoding="utf-8"
    )
    _file_answer(kb, _only(kb).id, "A")
    return general


@pytest.mark.parametrize("damage", DAMAGED)
def test_a_damaged_page_that_may_share_the_name_holds_the_answer(
    kb: Path, capsys: pytest.CaptureFixture[str], damage: str
) -> None:
    general = _asked_about_a_renamed_link(kb)
    other = kb / "wiki" / "other.md"
    other.write_bytes(DAMAGED[damage] or b"---\nname: Zed\n---\n")
    if DAMAGED[damage] is None:
        other.chmod(0)
    before = general.read_bytes()

    try:
        _ingest(kb, capsys)
    finally:
        other.chmod(0o644)

    assert general.read_bytes() == before
    assert "other.md" in _pending(kb).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("stem", "name", "held"),
    [("other", "Zed", False), ("a1b2c3d4-acme-inc", "Zed", True)],
)
def test_a_damaged_page_with_another_name_holds_only_by_its_file_name(
    kb: Path, capsys: pytest.CaptureFixture[str], stem: str, name: str, held: bool
) -> None:
    general = _asked_about_a_renamed_link(kb)
    (kb / "wiki" / f"{stem}.md").write_bytes(f"---\nname: {name}\n---\n".encode() + b"\xff\n")

    _ingest(kb, capsys)

    assert ("refines" in _meta(general)) is not held


@pytest.mark.parametrize("decision_type", ["question", "audit"])
def test_a_newer_agents_answer_that_cannot_apply_sets_no_persons_aside(
    kb: Path, capsys: pytest.CaptureFixture[str], decision_type: str
) -> None:
    from athenaeum.decision_answers import apply_decision_answers

    answers_dir = kb / "raw" / "answers"
    answers_dir.mkdir(parents=True)
    for stamp, who in (("20260101T000000Z", "human"), ("20260101T000001Z", "agent")):
        (answers_dir / f"{stamp}-{decision_type}-abc.md").write_text(
            f"---\ndecision_id: abc\ndecision_type: {decision_type}\nverdict: approve\n"
            f"resolved_at: '2026-01-01T00:00:00Z'\nanswerer: {{id: x, kind: {who}}}\n---\n",
            encoding="utf-8",
        )

    cli_main(["ingest-answers", "--path", str(kb)])
    report = apply_decision_answers(storage.facade_for(kb))

    superseded = [o.path.name for o in report.outcomes if o.error_code == "superseded"]
    assert superseded == []
    if decision_type == "question":
        # athenaeum#4259: an agent's file replaces a person's only when it was
        # applied. There is no such question, so both are tried and both refused.
        tried = sorted(o.path.name for o in report.outcomes if not o.applied)
        assert tried == sorted(path.name for path in answers_dir.glob("*-question-abc.md"))


@pytest.mark.parametrize("kind", ["unknown", "human"])
def test_a_rejected_correction_says_who_rejected_it(tmp_path: Path, kind: str) -> None:
    from athenaeum.decision_answers import write_decision_answer

    root = tmp_path / "knowledge"
    wiki = _seed(root, pages=2)
    path = _queue(wiki, [_block(1, {"uid": "p1"}, answer="").replace("- [x]", "- [ ]")])
    (root / "athenaeum.yaml").write_text(json.dumps(CONFIG), encoding="utf-8")
    [question] = parse_pending_questions(path)
    write_decision_answer(
        storage.facade_for(root),
        decision_id=question.id,
        decision_type="question",
        verdict="reject",
        answerer={"id": "zz", "kind": kind},
    )

    cli_main(["ingest-answers", "--path", str(root)])

    archive = (wiki / "_pending_questions_archive.md").read_text(encoding="utf-8")
    assert ("answerer unknown: rejected correction" in archive) is (kind == "unknown")
    assert ("operator rejected correction" in archive) is (kind == "human")


@pytest.mark.parametrize(
    ("kind", "stamp"),
    [("agent", "agent:x"), ("unknown", "unknown:unattributed"), ("human", "human")],
)
def test_a_resolution_claim_says_who_decided(
    kb: Path, monkeypatch: pytest.MonkeyPatch, kind: str, stamp: str
) -> None:
    from athenaeum import decision_answers

    answers_dir = kb / "raw" / "answers"
    answers_dir.mkdir(parents=True)
    (answers_dir / "20260101T000000Z-dimension-proposal-abc.md").write_text(
        "---\ndecision_id: abc\ndecision_type: dimension-proposal\nverdict: approve\n"
        f"resolved_at: '2026-01-01T00:00:00Z'\nanswerer: {{id: x, kind: {kind}}}\n---\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        decision_answers,
        "_apply_dimension_proposal_answer",
        lambda _store, answer, **_k: decision_answers.DecisionAnswerOutcome(
            path=answer.path,
            decision_id=answer.decision_id,
            decision_type=answer.decision_type,
            applied=True,
            error_code=None,
            message="",
        ),
    )

    cli_main(["ingest-answers", "--path", str(kb)])

    [claim] = (kb / "wiki" / "_resolution_claims.jsonl").read_text("utf-8").splitlines()
    assert json.loads(claim)["decided_by"] == stamp


def test_next_json_says_how_many_answers_are_held(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _direction(kb)
    path = _pending(kb)
    marked = "**Superseded answer**: x -- not applied: not one of the accepted words\n"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("**Conflict type**", marked + "**Conflict type**", 1), "utf-8")
    _cli(capsys, kb, "answer", "--id", _only(kb).id, "--type", "question",
         "--answer", '{"verdict": "maybe"}')
    _ingest(kb, capsys)

    only_held = json.loads(_cli(capsys, kb, "next", "--json"))
    other = _page(kb / "wiki", "o1", "o1", "One."), _page(kb / "wiki", "o2", "o2", "Two.")
    _raise(kb, *other, CompareOutcome(verdict="specialization", separator=["scope"]))
    with_one_open = json.loads(_cli(capsys, kb, "next", "--json"))

    assert only_held == {"id": None, "type": None, "held": 1}
    assert (with_one_open["type"], with_one_open["held"]) == ("question", 1)


def test_a_damaged_notify_entry_does_not_stop_the_notifications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import decision_notify

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    (tmp_path / "knowledge" / "wiki").mkdir(parents=True)
    store = storage.facade_for(tmp_path / "knowledge")
    monkeypatch.setattr(
        decision_notify,
        "queue_digest",
        lambda *a, **k: {"digest_id": "d", "actionable_now": [{"id": "1"}]},
    )
    settings = decision_notify.NotifySettings(
        attention="push", commands=[["true"]], min_interval_minutes=0
    )
    key = str(store.directory("wiki"))
    from athenaeum.verdicts import content_hash

    decision_notify._save_state(key, {"commands": {content_hash(json.dumps(["true"])): None}})

    assert decision_notify.maybe_notify(store, settings=settings).status == "sent"


@pytest.mark.parametrize("kind", ["unknown", "human"])
def test_a_ratification_by_an_unknown_answerer_is_kept_and_noted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    from athenaeum.decision_answers import write_decision_answer

    root = tmp_path / "knowledge"
    wiki = _seed(root, pages=2)
    page_path = wiki / "p1-person-1.md"
    seeded = page_path.read_text(encoding="utf-8")
    page_path.write_text(seeded.replace("---\n", "---\ncurrent_title: CTO\n", 1), "utf-8")
    path = _queue(wiki, [_block(1, {"uid": "p1"}, answer="").replace("- [x]", "- [ ]")])
    (root / "athenaeum.yaml").write_text(json.dumps(CONFIG), encoding="utf-8")
    [question] = parse_pending_questions(path)
    write_decision_answer(
        storage.facade_for(root),
        decision_id=question.id,
        decision_type="question",
        verdict="ratify",
        answerer={"id": "zz", "kind": kind},
    )

    cli_main(["ingest-answers", "--path", str(root)])

    out = capsys.readouterr().out
    page = (wiki / "p1-person-1.md").read_text(encoding="utf-8")
    source = f"user:pending-question:{question.id}"
    assert source + (":answerer-unknown" if kind == "unknown" else "") in page
    assert (":answerer-unknown" in page) is (kind == "unknown")
    archive = (wiki / "_pending_questions_archive.md").read_text(encoding="utf-8")
    assert ("operator-ratified" in archive) is (kind == "human")
    assert ("ratified correction, answerer unknown" in archive) is (kind == "unknown")
    assert ("ratified, answerer unknown" in out) is (kind == "unknown")

    later = {"record": "correction", "target": {"uid": "p1"}, "op": "set"}
    later |= {"field": "current_title", "value": "INTERN", "source": "api:vendor"}
    later["observed_at"] = "2099-01-01T00:00:00Z"
    batch = root / "raw" / "svc"
    batch.mkdir()
    (batch / "20260806T030000Z-1a2b3c4d.jsonl").write_text(_batch(later, submitter="svc"))
    _run_correction_phase(_make_ctx(root, CONFIG))

    assert "current_title: VP" in (wiki / "p1-person-1.md").read_text(encoding="utf-8")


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
