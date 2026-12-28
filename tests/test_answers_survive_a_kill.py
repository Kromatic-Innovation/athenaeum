# SPDX-License-Identifier: Apache-2.0
"""A pass killed at any write loses no answered question and applies none twice."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from athenaeum import answer_ingest
from athenaeum.answer_ingest import ingest_answers
from athenaeum.answers import parse_pending_questions, resolve_by_id, split_question_blocks
from tests.store_support import open_test_store

QUEUE = "wiki/_pending_questions.md"
ARCHIVE = "wiki/_pending_questions_archive.md"


class Killed(BaseException):
    """The process is gone: nothing catches it."""


def _question(name: str, box: str, answer: str, members: str = "", note: str = "") -> str:
    return (
        f'## [2026-04-20] Entity: "{name}" (from notes/{note or name}.md)\n'
        f"- [{box}] Is {name} right?\n\n{answer}\n\n"
        "**Conflict type**: principled\n"
        f"**Description**: they disagree\n{members}"
    ).rstrip()


OPEN = _question("open", " ", "")


def _store(root: Path) -> Path:
    for name in ("wiki", "raw/notes"):
        (root / name).mkdir(parents=True)
    for name in ("one", "two", "a", "b"):
        (root / f"raw/notes/{name}.md").write_text(f"About {name}.\n", encoding="utf-8")
    blocks = [
        _question("one", "x", "RULING one."),
        OPEN,
        _question("two", "x", "RULING two.\n\n---\n\nand more."),
        _question("again", "x", "More for one.", note="one"),
        _question("a", "x", "forget_a", "**Member paths**: notes/b.md\n"),
    ]
    (root / QUEUE).write_text(
        "# Pending Questions\n\n" + "\n\n---\n\n".join(blocks) + "\n", encoding="utf-8"
    )
    return root


def _pass(root: Path) -> int:
    return ingest_answers(root / QUEUE, open_test_store(root), config={})


class _Writes:
    """Counts the steps that change a file under *root*; stops the pass at one of them."""

    def __init__(self, patch: pytest.MonkeyPatch, root: Path) -> None:
        self.seen: list[str] = []
        self.at, self.after = 0, False
        for name in ("replace", "rename", "link", "unlink", "remove"):
            patch.setattr(os, name, self._wrap(getattr(os, name), name, str(root)))

    def _wrap(self, real, name: str, root: str):
        def step(*args, **kwargs):
            target = str(args[0] if name in ("unlink", "remove") else args[1])
            if self.at and len(self.seen) >= self.at:
                raise Killed  # already dead: no clean-up runs either
            if os.path.isabs(target) and not target.startswith(root):
                return real(*args, **kwargs)
            self.seen.append(f"{name} {target}")
            if len(self.seen) == self.at and not self.after:
                raise Killed
            result = real(*args, **kwargs)
            if len(self.seen) == self.at:
                raise Killed
            return result

        return step


def _state(root: Path) -> dict[str, object]:
    notes = root / "raw/notes"
    archive = (root / ARCHIVE).read_text(encoding="utf-8")
    return {
        "queue": split_question_blocks((root / QUEUE).read_text(encoding="utf-8")),
        "archived": sorted(block.split('"')[1] for block in split_question_blocks(archive)),
        "rulings": {
            name: (notes / f"{name}.md").read_text(encoding="utf-8").count("RULING")
            for name in ("one", "two")
        },
        "second ruling": (notes / "one.md").read_text(encoding="utf-8").count("More for one."),
        "members": sorted(p.name for p in notes.glob("[ab].md")),
        "answer notes": len(list((root / "raw/answers").glob("*.md"))),
    }


DONE = {
    "queue": [OPEN],
    "archived": ["a", "again", "one", "two"],
    "rulings": {"one": 1, "two": 1},
    "second ruling": 1,
    "members": ["b.md"],
    "answer notes": 4,
}


def test_a_kill_at_every_write_is_finished_by_the_next_pass(tmp_path: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        whole = _store(tmp_path / "whole")
        writes = _Writes(patch, tmp_path)
        assert _pass(whole) == 4
        steps = list(writes.seen)
    assert _state(whole) == DONE
    touched = " ".join(steps)
    for name in ("_pending_questions.md", "_pending_questions_archive.md", "one.md", "a.md"):
        assert name in touched

    wrong = {}
    for at in range(1, len(steps) + 1):
        for after in (False, True):
            root = _store(tmp_path / f"{at}-{after}")
            with pytest.MonkeyPatch.context() as patch:
                writes = _Writes(patch, tmp_path)
                writes.at, writes.after = at, after
                with pytest.raises(Killed):
                    _pass(root)
            _pass(root)
            if (found := _state(root)) != DONE:
                wrong[(steps[at - 1].rsplit("/", 1)[-1], after)] = found
    assert wrong == {}


@pytest.mark.parametrize("full", [ARCHIVE, QUEUE])
def test_a_full_disk_keeps_every_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full: str
) -> None:
    root = _store(tmp_path / "k")
    before = [b.split('"')[1] for b in split_question_blocks((root / QUEUE).read_text())]
    with monkeypatch.context() as patch:
        for name in ("replace", "rename", "link"):
            real = getattr(os, name)

            def refuse(src, dst, *args, _real=real, **kwargs):
                if str(dst).endswith(Path(full).name):
                    raise OSError(errno.ENOSPC, "No space left on device", str(dst))
                return _real(src, dst, *args, **kwargs)

            patch.setattr(os, name, refuse)
        with pytest.raises(OSError):
            _pass(root)
    left = [b.split('"')[1] for b in split_question_blocks((root / QUEUE).read_text())]
    assert left == before

    assert _pass(root) == 4
    assert _state(root) == DONE


def test_the_same_answer_to_a_question_raised_again_is_applied(tmp_path: Path) -> None:
    root = _store(tmp_path / "k")
    text = (root / QUEUE).read_text(encoding="utf-8")
    _pass(root)
    note = root / "raw/notes/one.md"
    note.write_text("About one, changed.\n", encoding="utf-8")
    (root / QUEUE).write_text(text, encoding="utf-8")
    _pass(root)
    assert "RULING one." in note.read_text(encoding="utf-8")


def test_an_answer_changed_after_a_kill_is_applied(tmp_path: Path) -> None:
    root = _store(tmp_path / "k")
    with pytest.MonkeyPatch.context() as patch:
        writes = _Writes(patch, tmp_path)
        _pass(_store(tmp_path / "count"))
        at = next(i for i, step in enumerate(writes.seen, 1) if Path(ARCHIVE).name in step)
    with pytest.MonkeyPatch.context() as patch:
        writes = _Writes(patch, tmp_path)
        writes.at = at
        with pytest.raises(Killed):
            _pass(root)
    queue = root / QUEUE
    text = queue.read_text(encoding="utf-8")
    assert text.count("**Archiving**: ") == 4
    queue.write_text(text.replace("RULING one.", "RULING one, changed."), encoding="utf-8")

    _pass(root)

    note = (root / "raw/notes/one.md").read_text(encoding="utf-8")
    assert "> RULING one, changed.\n" in note
    assert "Archiv" not in note
    assert split_question_blocks(queue.read_text(encoding="utf-8")) == [OPEN]


def test_a_note_the_store_signed_is_not_written_again(tmp_path: Path) -> None:
    root = _store(tmp_path / "k")
    text = (root / QUEUE).read_text(encoding="utf-8")
    _pass(root)
    for note in (root / "raw/answers").glob("*.md"):
        signed = note.read_text(encoding="utf-8").replace(
            "\n---\n\n", "\nathenaeum_source:\n  v: 1\n---\n\n", 1
        )
        note.write_text(signed, encoding="utf-8")
    (root / QUEUE).write_text(text, encoding="utf-8")
    _pass(root)
    assert _state(root)["answer notes"] == 4


def _delete_case(root: Path, members: str, *files: str) -> Path:
    """An answered `forget_a` whose note an earlier pass has written."""
    _store(root)
    for name in ("a", "b", "c"):
        path = root / f"raw/notes/{name}.md"
        path.write_text(f"About {name}.\n", encoding="utf-8")
    block = _question("a", "x", "forget_a", f"**Member paths**: {members}\n")
    (root / QUEUE).write_text(f"# Pending Questions\n\n{block}\n", encoding="utf-8")
    _pass(root)
    (root / ARCHIVE).unlink()
    (root / QUEUE).write_text(f"# Pending Questions\n\n{block}\n", encoding="utf-8")
    for name in ("a", "b", "c"):
        path = root / f"raw/notes/{name}.md"
        path.unlink(missing_ok=True)
        if name in files:
            path.write_text(f"About {name}.\n", encoding="utf-8")
    return root


def _left(root: Path) -> list[str]:
    return sorted(p.stem for p in (root / "raw/notes").glob("[abc].md"))


def test_one_of_three_files_gone_is_held_and_stays_held(tmp_path: Path) -> None:
    root = _delete_case(tmp_path / "k", "notes/b.md, notes/c.md", "b", "c")
    for _ in range(2):
        assert _pass(root) == 0
        assert _left(root) == ["b", "c"]
    assert "missing: notes/a.md" in (root / QUEUE).read_text(encoding="utf-8")


def test_a_file_that_is_still_there_is_deleted_though_the_other_is_gone(tmp_path: Path) -> None:
    root = _delete_case(tmp_path / "k", "notes/b.md", "a")
    assert _pass(root) == 1
    assert _left(root) == []


def test_a_short_answer_is_not_taken_for_the_start_of_a_longer_one(tmp_path: Path) -> None:
    root = _store(tmp_path / "k")
    note = root / "raw/notes/one.md"
    for answer in ("Yes.\n\nBut only in May.", "Yes."):
        block = _question("one", "x", answer)
        (root / QUEUE).write_text(f"# Pending Questions\n\n{block}\n", encoding="utf-8")
        _pass(root)
    assert note.read_text(encoding="utf-8").count("> Yes.") == 2


def test_text_typed_below_the_mark_is_applied_without_the_mark(tmp_path: Path) -> None:
    root = _store(tmp_path / "k")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(answer_ingest, "_add_to_archive", _killed)
        with pytest.raises(Killed):
            _pass(root)
    queue = root / QUEUE
    text = queue.read_text(encoding="utf-8")
    mark = next(line for line in text.splitlines() if line.startswith("**Archiving**"))
    queue.write_text(text.replace(mark, f"{mark}\n\nLATER words."), encoding="utf-8")

    _pass(root)

    note = (root / "raw/notes/one.md").read_text(encoding="utf-8")
    assert (note.count("RULING one."), note.count("LATER words.")) == (1, 1)
    archive = (root / ARCHIVE).read_text(encoding="utf-8")
    assert "LATER words." in archive
    assert "Archiving" not in note + archive
    assert split_question_blocks(queue.read_text(encoding="utf-8")) == [OPEN]


def _killed(*args: object) -> int:
    raise Killed


def test_a_persons_answer_gets_a_note_beside_an_agents(tmp_path: Path) -> None:
    root = _store(tmp_path / "k")
    queue = root / QUEUE
    for agent in ("bot", ""):
        block = _question("one", " ", "")
        queue.write_text(f"# Pending Questions\n\n{block}\n", encoding="utf-8")
        qid = parse_pending_questions(queue)[0].id
        assert resolve_by_id(queue, qid, "Same words.", agent=agent)["ok"]
        _pass(root)
    notes = [p.read_text(encoding="utf-8") for p in (root / "raw/answers").glob("*.md")]
    assert sorted("answered_by: agent:bot" in note for note in notes) == [False, True]


def test_a_held_delete_does_not_take_the_other_file(tmp_path: Path) -> None:
    root = _delete_case(tmp_path / "k", "notes/b.md")
    (root / "raw/answers").rename(root / "raw/gone")
    assert _pass(root) == 0  # both files are missing, so the question is held
    assert "**Write-back**: held" in (root / QUEUE).read_text(encoding="utf-8")
    (root / "raw/notes/b.md").write_text("About b.\n", encoding="utf-8")
    assert _pass(root) == 0
    assert _left(root) == ["b"]
    assert not (root / ARCHIVE).exists()


def _marked(root: Path, *blocks: str, below: str) -> Path:
    """A queue a pass was killed on right after marking *blocks*, then *below* typed in."""
    _store(root)
    queue = root / QUEUE
    text = "\n\n---\n\n".join(blocks)
    queue.write_text(f"# Pending Questions\n\n{text}\n", encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(answer_ingest, "_add_to_archive", _killed)
        with pytest.raises(Killed):
            _pass(root)
    lines = queue.read_text(encoding="utf-8").splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("**Archiving**"))
    lines[at + 1 : at + 1] = ["", below]
    queue.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root


def test_words_below_the_mark_of_a_delete_do_not_delete_the_other_file(tmp_path: Path) -> None:
    pair = _question("a", "x", "forget_a", "**Member paths**: notes/b.md\n")
    root = _marked(tmp_path / "k", pair, below="LATER words.")
    queue = root / QUEUE
    assert _left(root) == ["b"]
    assert _pass(root) == 0
    held = queue.read_text(encoding="utf-8")
    assert "**Write-back**: held" in held and "LATER words." in held
    assert "notes/a.md, notes/b.md" in held

    assert _pass(root) == 0
    assert queue.read_text(encoding="utf-8") == held
    # Another question's rewrite of the queue, and a further edit, change nothing.
    more = _question("one", "x", "RULING one.")
    queue.write_text(f"{held.replace('LATER', 'EVEN LATER')}\n---\n\n{more}\n", encoding="utf-8")
    assert _pass(root) == 1
    assert _pass(root) == 0
    assert _left(root) == ["b"]


def test_a_longer_answer_to_another_question_leaves_the_earlier_ruling(tmp_path: Path) -> None:
    root = _store(tmp_path / "k")
    blocks = [
        _question("one", "x", "Yes."),
        _question("again", "x", "Yes.\n\nBut May.", note="one"),
    ]
    for block in blocks:
        (root / QUEUE).write_text(f"# Pending Questions\n\n{block}\n", encoding="utf-8")
        _pass(root)
    assert (root / "raw/notes/one.md").read_text(encoding="utf-8").count("> Yes.") == 2
