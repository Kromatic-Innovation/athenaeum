# SPDX-License-Identifier: Apache-2.0
"""One answer pass parses a large queue file once, not once per answer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import answers as question_queue
from athenaeum import decision_answers, pass_memo, pending_merges, storage
from athenaeum.answers import parse_pending_questions
from athenaeum.cli import main
from athenaeum.decision_answers import write_decision_answer
from athenaeum.pending_merges import _make_id, parse_pending_merges, render_block
from athenaeum.storage import loading
from athenaeum.storage.runlock import RunLock
from tests.test_coordinate_answer_loop import _seed_underdetermined_coordinate_item

ARCHIVED = 2000
ANSWERS = 200
OPEN = 20


def _block(i: int, sources: list[str]) -> tuple[str, str]:
    name = f"Target {i}"
    block = render_block(
        merge_target_name=name,
        sources=sources,
        rationale="two notes",
        draft_merged_body=f"# Target {i}\n\nText.",
        confidence=0.5,
        created_at="2026-04-20",
    )
    return _make_id(sources, name), block


def _store(root: Path) -> list[str]:
    wiki, answers = root / "wiki", root / "raw" / "answers"
    wiki.mkdir(parents=True)
    answers.mkdir(parents=True)
    (root / "athenaeum.yaml").write_text("librarian:\n  max_runtime: 0\n", encoding="utf-8")
    pages = []
    for i in range(2 * OPEN):
        page = wiki / f"{i:08x}-p{i}.md"
        page.write_text(f"---\nuid: {i:08x}\ntype: concept\nname: P{i}\n---\nx\n", encoding="utf-8")
        pages.append(str(page))
    queued = [_block(i, pages[2 * i : 2 * i + 2]) for i in range(OPEN)]
    old = [_block(1000 + i, [f"/gone/{i}a.md", f"/gone/{i}b.md"]) for i in range(ARCHIVED)]
    for filename, blocks in (
        ("_pending_merges.md", queued),
        ("_pending_merges_archive.md", old),
    ):
        text = "# Pending Merges\n\n" + "\n\n---\n\n".join(b for _, b in blocks) + "\n"
        (wiki / filename).write_text(text, encoding="utf-8")
    ids = [ident for ident, _ in queued] + [ident for ident, _ in old]
    for n, ident in enumerate(ids[:ANSWERS]):
        (answers / f"20260501T{n:06d}Z-merge-{ident}.md").write_text(
            f"---\ndecision_id: '{ident}'\ndecision_type: merge\nverdict: reject\n"
            "resolved_at: '2026-05-01T00:00:00Z'\n---\n",
            encoding="utf-8",
        )
    return ids


def _counting(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> list[int]:
    real, seen = getattr(module, name), [0]

    def counted(*args: Any, **kwargs: Any) -> Any:
        seen[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)
    return seen


def test_a_pass_parses_each_merge_block_and_the_config_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "knowledge"
    _store(root)
    blocks = _counting(monkeypatch, pending_merges, "_parse_block_text")
    splits = _counting(monkeypatch, pending_merges, "_split_blocks_text")
    configs = _counting(monkeypatch, loading, "parse_config_checked")

    assert main(["ingest-answers", "--path", str(root)]) == 0

    wiki = root / "wiki"
    assert sum(pm.resolved for pm in parse_pending_merges(wiki / "_pending_merges.md")) == OPEN
    # Every block once, and once more each time a write changes its text.
    assert blocks[0] <= ARCHIVED + 4 * OPEN
    # A file is split again only after it is written.
    assert splits[0] <= 4 * OPEN + 4
    # Two of them by the index refresh that ends the command, whatever the number of answers.
    assert configs[0] <= 5


def _daily(root: Path, cache: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A tick a day after the last one: everything held is tried again."""
    stamp = cache / "answer-pass-stamp.json"
    data = json.loads(stamp.read_text(encoding="utf-8"))
    data["at"] = "2000-01-01T00:00:00Z"
    data.pop("digest", None)
    stamp.write_text(json.dumps(data), encoding="utf-8")
    main(["ingest", "--path", str(root), "--if-triggered"])
    capsys.readouterr()


def test_a_file_refused_for_good_is_judged_again_only_when_something_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, cache = tmp_path / "knowledge", tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    ids = _store(root)
    answers = root / "raw" / "answers"
    for path in sorted(answers.glob("*.md"))[1:]:
        path.unlink()
    gone = "0" * 12  # no such proposal
    for stamp, ident, verdict in (
        ("20260502T000000Z", gone, "reject"),
        ("20260502T000001Z", ids[1], "maybe"),  # not a verdict: not final
    ):
        (answers / f"{stamp}-merge-{ident}.md").write_text(
            f"---\ndecision_id: '{ident}'\ndecision_type: merge\nverdict: {verdict}\n"
            "resolved_at: '2026-05-01T00:00:00Z'\n---\n",
            encoding="utf-8",
        )
    main(["ingest", "--path", str(root)])
    capsys.readouterr()
    judged: list[str] = []
    real = decision_answers._apply_loaded_answer

    def judging(store: Any, path: Path, *args: Any, **kwargs: Any) -> Any:
        judged.append(path.name.split("-")[0])
        return real(store, path, *args, **kwargs)

    monkeypatch.setattr(decision_answers, "_apply_loaded_answer", judging)

    _daily(root, cache, capsys)
    first = list(judged)
    _daily(root, cache, capsys)
    # A proposal of that id turns up: its answer is judged again.
    queue = root / "wiki" / "_pending_merges.md"
    block = _block(5000, ["/gone/x.md", "/gone/y.md"])[1]
    queue.write_text(queue.read_text(encoding="utf-8") + f"\n---\n\n{block}\n", encoding="utf-8")
    later, _ = _block(5000, ["/gone/x.md", "/gone/y.md"])
    (answers / f"20260502T000002Z-merge-{later}.md").write_text(
        f"---\ndecision_id: '{later}'\ndecision_type: merge\nverdict: reject\n"
        "resolved_at: '2026-05-01T00:00:00Z'\n---\n",
        encoding="utf-8",
    )
    del judged[:]
    _daily(root, cache, capsys)

    # The applied file is "already resolved" from the first retry on, then left alone.
    assert first == ["20260501T000000Z", "20260502T000001Z"]
    assert judged == ["20260502T000001Z", "20260502T000002Z"]


def test_a_refused_file_is_judged_again_when_its_queue_block_appears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, cache = tmp_path / "knowledge", tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    _store(root)
    answers = root / "raw" / "answers"
    for path in answers.glob("*.md"):
        path.unlink()
    ident, block = _block(5000, [str(p) for p in sorted((root / "wiki").glob("0*.md"))[:2]])
    (answers / f"20260502T000000Z-merge-{ident}.md").write_text(
        f"---\ndecision_id: '{ident}'\ndecision_type: merge\nverdict: reject\n"
        "resolved_at: '2026-05-01T00:00:00Z'\n---\n",
        encoding="utf-8",
    )
    main(["ingest", "--path", str(root)])
    queue = root / "wiki" / "_pending_merges.md"
    queue.write_text(queue.read_text(encoding="utf-8") + f"\n---\n\n{block}\n", encoding="utf-8")

    _daily(root, cache, capsys)

    [pm] = [p for p in parse_pending_merges(queue) if p.id == ident]
    assert pm.resolved


def _held_at_most(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The most texts, and block entries, the pass memo held at any moment."""
    most = {"texts": 0, "blocks": 0}
    real = pass_memo.latest

    def watched(kind: str, text: str, compute: Any) -> Any:
        value = real(kind, text, compute)
        texts = len(pass_memo.kept("merges")) + len(pass_memo.kept("merge blocks"))
        most["texts"] = max(most["texts"], texts)
        most["blocks"] = max(most["blocks"], sum(len(d) for d in pass_memo.kept("merges")))
        return value

    monkeypatch.setattr(pending_merges, "latest", watched)
    return most


@pytest.mark.parametrize("applied", [5, OPEN])
def test_what_a_pass_keeps_does_not_grow_with_the_answers_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, applied: int
) -> None:
    root = tmp_path / "knowledge"
    _store(root)
    for path in sorted((root / "raw" / "answers").glob("*.md"))[applied:]:
        path.unlink()
    most = _held_at_most(monkeypatch)

    assert main(["ingest-answers", "--path", str(root)]) == 0

    wiki = root / "wiki"
    assert sum(p.resolved for p in parse_pending_merges(wiki / "_pending_merges.md")) == applied
    # Two files, and texts no file is named for: two of each, however many writes.
    assert most["texts"] <= 12
    assert most["blocks"] <= 2 * (ARCHIVED + OPEN) + 2 * OPEN


def _merge_answer(answers: Path, stamp: str, ident: str, verdict: str, who: str = "") -> Path:
    path = answers / f"{stamp}-merge-{ident}.md"
    path.write_text(
        f"---\ndecision_id: '{ident}'\ndecision_type: merge\nverdict: {verdict}\n"
        f"resolved_at: '2026-05-01T00:00:00Z'\n{who}---\n",
        encoding="utf-8",
    )
    return path


def _emptied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, list[str]]:
    root, cache = tmp_path / "knowledge", tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    ids = _store(root)
    for path in (root / "raw" / "answers").glob("*.md"):
        path.unlink()
    return root, cache, ids


def test_an_answer_superseded_is_applied_once_the_newer_one_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, cache, ids = _emptied(tmp_path, monkeypatch)
    answers = root / "raw" / "answers"
    _merge_answer(answers, "20260502T000000Z", ids[0], "reject")
    newer = _merge_answer(answers, "20260502T000001Z", ids[0], "maybe")
    queue = root / "wiki" / "_pending_merges.md"
    main(["ingest", "--path", str(root)])
    _daily(root, cache, capsys)
    assert not [p for p in parse_pending_merges(queue) if p.id == ids[0] and p.resolved]

    newer.unlink()
    _daily(root, cache, capsys)

    assert [p.resolved for p in parse_pending_merges(queue) if p.id == ids[0]] == [True]


@pytest.mark.parametrize(
    "recorded", ['"text"', "[1]", "7", '{"a.md": 1}', "null"], ids=str
)
def test_a_damaged_record_of_refusals_is_started_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    recorded: str,
) -> None:
    root, cache, ids = _emptied(tmp_path, monkeypatch)
    _merge_answer(root / "raw" / "answers", "20260502T000000Z", "0" * 12, "reject")
    main(["ingest", "--path", str(root)])
    stamp = cache / "answer-pass-stamp.json"
    data = json.loads(stamp.read_text(encoding="utf-8"))
    data["settled"] = json.loads(recorded)
    stamp.write_text(json.dumps(data), encoding="utf-8")

    _daily(root, cache, capsys)

    kept = json.loads(stamp.read_text(encoding="utf-8"))
    assert "failures" not in kept
    assert list(kept["settled"]) == [f"20260502T000000Z-merge-{'0' * 12}.md"]


def test_who_gave_another_answer_is_part_of_what_was_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, cache, _ids = _emptied(tmp_path, monkeypatch)
    answers = root / "raw" / "answers"
    gone = "0" * 12
    older = _merge_answer(answers, "20260502T000000Z", gone, "reject")
    _merge_answer(answers, "20260502T000001Z", gone, "reject")
    main(["ingest", "--path", str(root)])
    stamp = cache / "answer-pass-stamp.json"
    before = json.loads(stamp.read_text(encoding="utf-8"))["settled"]

    _merge_answer(
        answers, "20260502T000001Z", gone, "reject", who="answerer: {id: bot, kind: agent}\n"
    )
    _daily(root, cache, capsys)

    after = json.loads(stamp.read_text(encoding="utf-8"))["settled"]
    assert after[older.name] != before[older.name]


@pytest.mark.parametrize("kind", ["coordinate", "audit"])
def test_only_a_queue_block_answer_is_ever_left_alone(kind: str) -> None:
    for code in ("superseded", "already_resolved", "already_answered", "id_not_found"):
        refused = decision_answers.DecisionAnswerOutcome(
            path=Path("x.md"),
            decision_id="x",
            decision_type=kind,
            applied=False,
            error_code=code,
            message="",
        )
        assert not decision_answers._is_final(refused)


def test_a_refusal_is_not_recorded_when_its_block_changed_during_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, cache, ids = _emptied(tmp_path, monkeypatch)
    answers = root / "raw" / "answers"
    _merge_answer(answers, "20260502T000000Z", ids[0], "reject")
    _merge_answer(answers, "20260502T000001Z", ids[0], "reject")

    main(["ingest", "--path", str(root)])

    stamp = json.loads((cache / "answer-pass-stamp.json").read_text(encoding="utf-8"))
    # The newer one was applied, so the older one's block is not as it was judged.
    assert stamp["settled"] == {}


def test_a_caller_that_changes_the_configuration_does_not_change_the_next(
    tmp_path: Path,
) -> None:
    (tmp_path / "athenaeum.yaml").write_text("librarian:\n  max_runtime: 5\n", encoding="utf-8")

    with pass_memo.one_pass():
        first = loading.load_config(tmp_path)
        first["librarian"]["max_runtime"] = 99
        second = loading.load_config(tmp_path)

    assert second["librarian"]["max_runtime"] == 5


def test_a_coordinate_answer_refused_once_is_applied_when_its_item_opens_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, cache = tmp_path / "knowledge", tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    (root / "raw" / "answers").mkdir(parents=True)
    store = storage.facade_for(root)
    with RunLock(root) as lock:
        _a, _b, _ida, _idb, _pair, pq = _seed_underdetermined_coordinate_item(store, lock)
    queue = root / "wiki" / "_pending_questions.md"
    write_decision_answer(store, decision_id=pq.id, decision_type="coordinate", verdict="dismiss")
    queue.write_text(queue.read_text(encoding="utf-8").replace("- [ ]", "- [x]"), "utf-8")
    main(["ingest", "--path", str(root)])
    queue.write_text(queue.read_text(encoding="utf-8").replace("- [x]", "- [ ]"), "utf-8")
    applied: list[bool] = []
    real = decision_answers._apply_loaded_answer

    def judging(*args: Any, **kwargs: Any) -> Any:
        outcome = real(*args, **kwargs)
        applied.append(outcome.applied)
        return outcome

    monkeypatch.setattr(decision_answers, "_apply_loaded_answer", judging)

    _daily(root, cache, capsys)

    assert applied == [True]


def _questions(root: Path, answered: int, open_: int = 40) -> None:
    """A queue of questions, *answered* of them with an answer file waiting."""
    path = root / "wiki" / "_pending_questions.md"
    path.write_text(
        "# Pending Questions\n\n"
        + "\n---\n\n".join(
            f'## [2026-04-20] Entity: "E{i}" (from sessions/s.md)\n'
            f"- [ ] Which for {i}?\n**Conflict type**: factual\n"
            f"**Description**: two of them, number {i}.\n"
            for i in range(open_)
        ),
        encoding="utf-8",
    )
    for n, question in enumerate(parse_pending_questions(path)[:answered]):
        (root / "raw" / "answers" / f"20260503T{n:06d}Z-question-{question.id}.md").write_text(
            f"---\ndecision_id: '{question.id}'\ndecision_type: question\nverdict: the first\n"
            "resolved_at: '2026-05-01T00:00:00Z'\n---\n",
            encoding="utf-8",
        )


@pytest.mark.parametrize("applied", [5, 30])
def test_what_a_pass_keeps_does_not_grow_with_the_questions_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, applied: int
) -> None:
    root = tmp_path / "knowledge"
    _store(root)
    for path in (root / "raw" / "answers").glob("*.md"):
        path.unlink()
    (root / "raw" / "sessions").mkdir()
    (root / "raw" / "sessions" / "s.md").write_text("---\nname: s\n---\nx\n", encoding="utf-8")
    _questions(root, applied)
    most = {"texts": 0, "blocks": 0}
    real = pass_memo.latest

    def watched(kind: str, text: str, compute: Any) -> Any:
        value = real(kind, text, compute)
        texts = len(pass_memo.kept("questions")) + len(pass_memo.kept("question blocks"))
        most["texts"] = max(most["texts"], texts)
        most["blocks"] = max(most["blocks"], sum(len(d) for d in pass_memo.kept("questions")))
        return value

    monkeypatch.setattr(question_queue, "latest", watched)

    assert main(["ingest-answers", "--path", str(root)]) == 0

    assert len(parse_pending_questions(root / "wiki" / "_pending_questions.md")) == 40 - applied
    # The queue, its archive, and texts no file is named for: two of each.
    assert most["texts"] <= 12
    assert most["blocks"] <= 2 * (40 + 2 * 30)
    assert pass_memo.kept("questions") == pass_memo.kept("question blocks") == []


def test_outside_a_pass_nothing_is_kept(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    (tmp_path / "raw" / "answers").mkdir(parents=True)
    _questions(tmp_path, 0)

    first = parse_pending_questions(tmp_path / "wiki" / "_pending_questions.md")
    second = parse_pending_questions(tmp_path / "wiki" / "_pending_questions.md")

    assert first[0] is not second[0]
    assert pass_memo.kept("questions") == []


@pytest.mark.parametrize("opened", ["the first", "the second"])
def test_every_block_of_an_id_is_part_of_what_was_judged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opened: str,
) -> None:
    root, cache, ids = _emptied(tmp_path, monkeypatch)
    queue = root / "wiki" / "_pending_merges.md"
    head, _, rest = queue.read_text(encoding="utf-8").partition("## ")
    block = ("## " + rest.split("\n---\n")[0]).rstrip()
    done = block.replace("- [ ]", "- [x]", 1) + "\n**Decision**: reject"

    def two(first: str, second: str) -> str:
        return f"{head}{first}\n\n---\n\n{second}\n"

    queue.write_text(two(done, done), encoding="utf-8")
    assert [p.id for p in parse_pending_merges(queue)] == [ids[0], ids[0]]
    _merge_answer(root / "raw" / "answers", "20260502T000000Z", ids[0], "reject")
    main(["ingest", "--path", str(root)])
    queue.write_text(
        two(block, done) if opened == "the first" else two(done, block), encoding="utf-8"
    )
    judged: list[str] = []
    real = decision_answers._apply_loaded_answer

    def judging(store: Any, path: Path, *args: Any, **kwargs: Any) -> Any:
        judged.append(path.name)
        return real(store, path, *args, **kwargs)

    monkeypatch.setattr(decision_answers, "_apply_loaded_answer", judging)

    _daily(root, cache, capsys)

    assert judged == [f"20260502T000000Z-merge-{ids[0]}.md"]
