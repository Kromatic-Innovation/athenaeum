# SPDX-License-Identifier: Apache-2.0
"""Nothing is closed or re-submitted unless it is proven gone (athenaeum#4242)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from athenaeum import answer_ingest, storage
from athenaeum.answer_ingest import IngestAnswersReport
from athenaeum.answer_targets import Places
from athenaeum.answers import parse_pending_questions
from athenaeum.cli import main
from tests.test_4242_answers_get_applied import (
    PASSAGES,
    _archive,
    _later,
    _note_block,
    _resubmitted,
    _root,
    _snapshot,
)
from tests.test_ingest_answers_pass_4184 import CONFIG, _block, _pending, _run

PAIR = "aaaaaaaa-acme+bbbbbbbb-acme-inc"
ONE = "The rockets one."


def _page(path: Path, uid: str, name: str, extra: str = "") -> None:
    path.write_text(
        f"---\nuid: {uid}\ntype: concept\nname: {name}\n{extra}---\nB.\n", encoding="utf-8"
    )


def _fold_block(answer: str = "approve") -> str:
    return (
        f'## [2026-04-20] Entity: "Acme" (from comparator:{PAIR})\n'
        "- [x] Are these the same?\n"
        "**Conflict type**: duplicate\n"
        "**Description**: Same thing twice.\n"
        f"\n{answer}\n"
    )


def _two_passes(
    root: Path, monkeypatch: pytest.MonkeyPatch, hours: float = 25, cfg: Any = None
) -> tuple[IngestAnswersReport, IngestAnswersReport]:
    first = _run(root, cfg)
    _later(monkeypatch, hours)
    return first, _run(root, cfg)


def _settled(report: IngestAnswersReport) -> bool:
    return bool(report.closed or report.reingested or report.folds_applied)


# --- a lost note --------------------------------------------------------------


def _away_volume(root: Path, tmp_path: Path) -> dict[str, Any]:
    return {**CONFIG, "recall": {"extra_intake_roots": [str(tmp_path / "vol")]}}


def _linked_away(root: Path, tmp_path: Path) -> None:
    (root / "raw" / "sessions" / "link").symlink_to(tmp_path / "vol")


NOTE_CASES: dict[str, Any] = {
    "raw emptied": lambda r, t: (shutil.rmtree(r / "raw"), (r / "raw").mkdir()),
    "raw missing": lambda r, t: shutil.rmtree(r / "raw"),
    "cloud placeholder": lambda r, t: (r / "raw" / "sessions" / ".gone.md.icloud").write_text("x"),
    "quarantined": lambda r, t: (
        (r / "wiki" / "_quarantine").mkdir(),
        (r / "wiki" / "_quarantine" / "sessions__gone.md").write_text("x"),
    ),
    "moved to another folder": lambda r, t: (
        (r / "raw" / "other").mkdir(),
        (r / "raw" / "other" / "gone.md").write_text("x"),
    ),
    "dangling link": lambda r, t: (r / "raw" / "sessions" / "gone.md").symlink_to(t / "nope.md"),
    "linked folder away": lambda r, t: (
        shutil.rmtree(r / "raw" / "sessions"),
        (r / "raw" / "sessions").symlink_to(t / "vol"),
    ),
    "intake volume away": _away_volume,
}


@pytest.mark.parametrize("case", NOTE_CASES)
def test_a_note_that_may_still_exist_is_held_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    root, wiki = _root(tmp_path)
    _pending(wiki, [_note_block(ONE)])
    made = NOTE_CASES[case](root, tmp_path)
    cfg = made if isinstance(made, dict) else None

    for report in _two_passes(root, monkeypatch, cfg=cfg):
        assert (_settled(report), report.held) == (False, 1)

    assert _resubmitted(root) == []


def test_one_of_several_notes_gone_is_not_enough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    (root / "raw" / "sessions" / "kept.md").write_text("x", encoding="utf-8")
    block = _note_block(ONE, extra="**Member paths**: sessions/gone.md, sessions/kept.md\n")
    _pending(wiki, [block])

    first, second = _two_passes(root, monkeypatch)

    assert not _settled(first) and not _settled(second)


@pytest.mark.parametrize("what", ["raw/", "a folder in it"])
def test_an_unlistable_folder_keeps_it_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    root, wiki = _root(tmp_path)
    (root / "raw" / "other").mkdir()
    (root / "raw" / "other" / "n.md").write_text("x", encoding="utf-8")
    _pending(wiki, [_note_block(ONE)])
    locked = root / "raw" if what == "raw/" else root / "raw" / "other"
    _run(root)
    _later(monkeypatch, 25)
    locked.chmod(0o000 if what != "raw/" else 0o300)

    try:
        report = _run(root)
    finally:
        locked.chmod(0o755)

    assert not _settled(report)


def test_it_takes_a_day_and_nearly_every_other_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    for n in range(20):
        (root / "raw" / "sessions" / f"n{n}.md").write_text("x", encoding="utf-8")
    _pending(wiki, [_note_block(ONE)])
    assert not _settled(_run(root))
    _later(monkeypatch, 23)
    assert not _settled(_run(root))
    for n in range(10):
        (root / "raw" / "sessions" / f"n{n}.md").unlink()
    _later(monkeypatch, 25)
    assert not _settled(_run(root))  # half of raw/ is away too
    _later(monkeypatch, 55)
    assert not _settled(_run(root))  # and may still come back (athenaeum#4304)
    _later(monkeypatch, 25 + 30 * 24)
    assert not _settled(_run(root))  # it settled at half: start again
    _later(monkeypatch, 50 + 30 * 24)

    assert _run(root).reingested == 1


def test_a_note_that_comes_back_starts_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    note = root / "raw" / "sessions" / "gone.md"
    _pending(wiki, [_note_block(ONE)])
    _run(root)
    note.write_text("---\nname: n\n---\nBody.\n", encoding="utf-8")
    _later(monkeypatch, 25)

    _run(root)

    assert "seen missing since" not in (wiki / "_pending_questions.md").read_text("utf-8")
    assert _resubmitted(root) == []


def test_a_named_compiled_page_or_a_recalled_source_is_never_resubmitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    named = _note_block(ONE, extra="").replace(
        "**Conflict type**", "**Compiled page**: wiki/none.md\n**Conflict type**"
    )
    recalled = _note_block(ONE).replace("sessions/gone.md", "recall-offcorpus:abc")
    _pending(wiki, [named, recalled])

    _first, second = _two_passes(root, monkeypatch)

    assert not _settled(second)
    assert _resubmitted(root) == []


def test_an_answer_already_resubmitted_is_not_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    path = _pending(wiki, [_note_block(ONE)])
    asked = path.read_text(encoding="utf-8")
    _two_passes(root, monkeypatch)
    for note in _resubmitted(root):
        note.unlink()  # compiled, as a later run would
    path.write_text(asked, encoding="utf-8")  # the queue rewrite never landed

    _run(root)
    _later(monkeypatch, 60)
    _run(root)

    assert _resubmitted(root) == []


def test_a_closed_answer_settles_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, wiki = _root(tmp_path)
    block = _note_block("yes", body=PASSAGES).replace(
        "**Conflict type**", "**Fingerprint**: abc123\n**Conflict type**"
    )
    _pending(wiki, [block])
    recorded: list[str] = []
    monkeypatch.setattr(
        answer_ingest, "record_resolution", lambda *a, **k: recorded.append(k["fingerprint"])
    )

    _first, second = _two_passes(root, monkeypatch)

    assert len(second.closed) == 1
    assert recorded == []
    assert "**Write-back**: closed" in _archive(wiki)


@pytest.mark.parametrize(("who", "heading"), [("unknown", "Ruling (answerer unknown)")])
def test_the_note_of_an_unknown_answerer_is_headed_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, who: str, heading: str
) -> None:
    root, wiki = _root(tmp_path)
    path = _pending(wiki, [_note_block("").replace("- [x]", "- [ ]")])
    [pq] = parse_pending_questions(path)
    argv = ["decisions", "answer", "--id", pq.id, "--type", "question", "--path", str(root)]
    argv += ["--answer", json.dumps({"verdict": ONE}), "--answerer-id", "x"]
    assert main([*argv, "--answerer-kind", who]) == 0

    _two_passes(root, monkeypatch)

    [note] = _resubmitted(root)
    assert f"## {heading}" in note.read_text(encoding="utf-8")


def test_a_recalled_source_is_never_resubmitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    _pending(wiki, [_note_block(ONE).replace("sessions/gone.md", "recall-offcorpus:abc")])

    _first, second = _two_passes(root, monkeypatch)

    assert not _settled(second)
    assert _resubmitted(root) == []


def test_every_named_note_is_looked_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, wiki = _root(tmp_path)
    (root / "raw" / "other").mkdir()
    (root / "raw" / "other" / "moved.md").write_text("x", encoding="utf-8")
    extra = "**Member paths**: sessions/gone.md, sessions/moved.md\n"
    _pending(wiki, [_note_block(ONE, extra=extra)])

    _first, second = _two_passes(root, monkeypatch)

    assert not _settled(second)


def test_a_folder_that_cannot_be_listed_from_the_start_keeps_it_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    vault = tmp_path / "vault"
    (vault / "locked").mkdir(parents=True)
    (vault / "locked" / "gone.md").write_text("x", encoding="utf-8")
    _pending(wiki, [_note_block(ONE)])
    cfg = {**CONFIG, "recall": {"extra_intake_roots": [str(vault)]}}
    (vault / "locked").chmod(0o000)

    try:
        first, second = _two_passes(root, monkeypatch, cfg=cfg)
    finally:
        (vault / "locked").chmod(0o755)

    assert not _settled(first) and not _settled(second)
    assert "cannot be read" in (wiki / "_pending_questions.md").read_text("utf-8")


# --- a page a correction or a fold names ---------------------------------------


def _surface_cfg(tmp_path: Path) -> dict[str, Any]:
    surface = tmp_path / "surf"
    surface.mkdir(exist_ok=True)
    return {
        **CONFIG,
        "storage": {
            "adapters": {"notes": {"backing_store": "markdown", "surface_root": str(surface)}}
        },
    }


CORRECTION_CASES = [
    "only underscore files left",
    "half the wiki away",
    "another page unreadable",
    "on a second surface",
    "a file of that uid",
    "a name that never had a page",
]


@pytest.mark.parametrize("case", CORRECTION_CASES)
def test_a_correction_whose_page_may_exist_stays_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    root, wiki = _root(tmp_path)
    (wiki / "p1-person-1.md").unlink()
    target: dict[str, Any] = {"uid": "p1"}
    cfg = None
    if case == "a name that never had a page":
        target = {"type": "person", "name": "Ada Newperson"}
    _pending(wiki, [_block(1, target)])
    (root / "athenaeum.yaml").write_text(json.dumps(CONFIG), encoding="utf-8")
    if case == "only underscore files left":
        for page in wiki.glob("p*.md"):
            page.unlink()
    elif case == "another page unreadable":
        (wiki / "zz.md").write_bytes(b"---\nname: Zz\n---\n\xff\n")
    elif case == "a file of that uid":
        (wiki / "p1-new-name.md").write_text("no frontmatter\n", encoding="utf-8")
    elif case == "on a second surface":
        cfg = _surface_cfg(tmp_path)
        _page(tmp_path / "surf" / "p1-s.md", "p1", "S")
    if case == "half the wiki away":
        _run(root)
        (wiki / "p0-person-0.md").unlink()
        (wiki / "p2-person-2.md").rename(tmp_path / "away.md")
        _page(wiki / "p7-person-7.md", "p7", "Seven")
        (wiki / "p7-person-7.md").unlink()
        _later(monkeypatch, 25)
        report = _run(root)
    else:
        _first, report = _two_passes(root, monkeypatch, cfg=cfg)

    assert not report.closed


FOLD_CASES = [
    "renamed, uid kept",
    "renamed, name kept",
    "on a second surface",
    "wiki without pages",
    "unreadable",
    "two files of one id",
    "renamed with a new name, uid kept",
    "on a sensitive surface, renamed",
]


@pytest.mark.parametrize("case", FOLD_CASES)
def test_a_fold_whose_page_may_exist_is_not_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    root, wiki = _root(tmp_path)
    _page(wiki / "aaaaaaaa-acme.md", "aaaaaaaa", "Acme")
    other = wiki / "bbbbbbbb-acme-inc.md"
    _page(other, "bbbbbbbb", "Acme Inc")
    cfg: dict[str, Any] | None = None
    if case == "renamed, uid kept":
        other.rename(wiki / "bbbbbbbb-acme-incorporated.md")
    elif case == "renamed with a new name, uid kept":
        _page(other, "bbbbbbbb", "Something Else")
        other.rename(wiki / "other-file.md")
    elif case == "on a sensitive surface, renamed":
        (root / "excluded").mkdir()
        other.rename(root / "excluded" / "other-file.md")
    elif case == "renamed, name kept":
        # Neither the file name nor a uid says so: only the name does.
        other.rename(wiki / "other-file.md")
        (wiki / "other-file.md").write_text(
            "---\ntype: concept\nname: Acme Inc\n---\nB.\n", encoding="utf-8"
        )
    elif case == "on a second surface":
        cfg = _surface_cfg(tmp_path)
        other.rename(tmp_path / "surf" / other.name)
    elif case == "wiki without pages":
        for page in wiki.glob("*.md"):
            page.unlink()
    elif case == "unreadable":
        other.write_bytes(b"---\nname: Acme Inc\n---\n\xff\n")
    elif case == "two files of one id":
        shutil.copy(other, wiki / "bbbbbbbb-acme--inc.md")
    path = _pending(wiki, [_fold_block()])
    (root / "athenaeum.yaml").write_text(json.dumps(cfg or CONFIG), encoding="utf-8")

    assert main(["ingest-answers", "--path", str(root)]) == 0
    _later(monkeypatch, 25)
    assert main(["ingest-answers", "--path", str(root)]) == 0

    archive = wiki / "_pending_questions_archive.md"
    assert not archive.exists() or "**Write-back**: closed" not in archive.read_text("utf-8")
    assert path.exists()


def test_a_second_pass_that_finds_nothing_new_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    _pending(wiki, [_note_block(ONE)])
    _run(root)
    before = _snapshot(root)

    _run(root)

    assert _snapshot(root) == before



# --- records on a sensitive surface ---------------------------------------------


def _fold_with_excluded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, records: dict[str, bytes]
) -> None:
    root, wiki = _root(tmp_path)
    _page(wiki / "aaaaaaaa-acme.md", "aaaaaaaa", "Acme")
    excluded = root / "excluded"
    excluded.mkdir()
    for name, data in records.items():
        (excluded / name).write_bytes(data)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    _pending(wiki, [_fold_block()])
    assert main(["ingest-answers", "--path", str(root)]) == 0
    _later(monkeypatch, 25)
    assert main(["ingest-answers", "--path", str(root)]) == 0


CONTACT = b"---\nidentifier: ada@example.org\n---\n"


def _closed_fold(wiki_parent: Path) -> bool:
    archive = wiki_parent / "knowledge" / "wiki" / "_pending_questions_archive.md"
    return archive.exists() and "**Write-back**: closed" in archive.read_text("utf-8")


def test_records_without_an_id_do_not_keep_everything_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fold_with_excluded(tmp_path, monkeypatch, {"contact-ada.md": CONTACT})

    assert _closed_fold(tmp_path)


SENSITIVE_HELD = {
    "the page is there, renamed": {"other.md": b"---\nuid: bbbbbbbb\n---\n"},
    "a file of that id": {"bbbbbbbb-x.md": CONTACT},
    "a record that does not parse": {"c.md": b"---\nuid: bbbbbbbb\nx: [\n---\n"},
    "a record that is not text": {"c.md": b"---\nuid: cccccccc\n---\n\xff\n"},
}


@pytest.mark.parametrize("case", SENSITIVE_HELD)
def test_a_record_that_may_be_the_page_keeps_it_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _fold_with_excluded(tmp_path, monkeypatch, SENSITIVE_HELD[case])

    assert not _closed_fold(tmp_path)


def test_an_unreadable_record_keeps_it_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    _page(wiki / "aaaaaaaa-acme.md", "aaaaaaaa", "Acme")
    (root / "excluded").mkdir()
    record = root / "excluded" / "locked.md"
    record.write_bytes(CONTACT)
    record.chmod(0)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    _pending(wiki, [_fold_block()])

    try:
        assert main(["ingest-answers", "--path", str(root)]) == 0
        _later(monkeypatch, 25)
        assert main(["ingest-answers", "--path", str(root)]) == 0
    finally:
        record.chmod(0o644)

    assert not _closed_fold(tmp_path)


def test_a_uid_with_a_leading_zero_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    (wiki / "p1-person-1.md").unlink()
    (wiki / "other-title.md").write_text(
        "---\nuid: 01234567\ntype: person\nname: Other\n---\nB.\n", encoding="utf-8"
    )
    places = Places(storage.facade_for(root), None, raw=root / "raw", wiki=wiki)

    assert "01234567" in places.page_state("01234567")


def test_a_leading_zero_uid_on_a_record_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    (root / "excluded").mkdir()
    (root / "excluded" / "r.md").write_bytes(b"---\nuid: 01234567\n---\n")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    places = Places(storage.facade_for(root), None, raw=root / "raw", wiki=wiki)

    assert "01234567" in places.page_state("01234567")


@pytest.mark.parametrize(
    ("since", "gone", "restarted"),
    [("1970-01-01T00:05:00Z", False, True), ("2026-12-24T00:00:00Z", True, False)],
)
def test_a_first_sighting_over_a_year_old_starts_again(
    tmp_path: Path, since: str, gone: bool, restarted: bool
) -> None:
    root, wiki = _root(tmp_path)
    places = Places(storage.facade_for(root), None, raw=root / "raw", wiki=wiki)
    block = f"**Write-back**: held \u2014 x is not found; seen missing since {since} (files wiki=1)"
    now = "2026-12-26T00:00:00Z"

    said, reason = places.judge(block, "x", lambda: "", now, pages=True)

    assert (said, f"since {now}" in reason) == (gone, restarted)


def test_within_a_day_of_the_first_sighting_nothing_is_searched(tmp_path: Path) -> None:
    root, wiki = _root(tmp_path)
    places = Places(storage.facade_for(root), None, raw=root / "raw", wiki=wiki)
    block = (
        "**Write-back**: held \u2014 x is not found; "
        "seen missing since 2026-12-26T00:00:00Z (files wiki=1)"
    )

    def searched() -> str:
        raise AssertionError("searched")

    assert places.judge(block, "x", searched, "2026-12-26T23:00:00Z", pages=True)[0] is False
