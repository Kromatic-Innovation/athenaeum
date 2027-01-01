# SPDX-License-Identifier: Apache-2.0
"""A short-lived memory expires on local days, its date does not creep (athenaeum#4538)
and it gives no other memory its end (athenaeum#4541)."""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import athenaeum.librarian as librarian
import athenaeum.merge as merge_mod
from athenaeum import audit, clusters, storage
from athenaeum._cmd_run import add_run_subparser, cmd_run
from athenaeum.comparator import widen_dimension
from athenaeum.dimensions import build_registry
from athenaeum.init import init_knowledge_dir
from athenaeum.intake import discover_auto_memory_files
from athenaeum.merge_resolution import rewrite_inbound_wikilinks
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.request_context import RequestContext
from athenaeum.storage.markers import pointer_text
from tests.conftest import init_git_repo
from tests.test_audit import _wiki_store
from tests.test_merge_drop_guard_4152 import _approve, _proposal
from tests.test_merge_drop_guard_4152 import _page as _wiki_page
from tests.test_merge_drop_guard_4152 import _run as _scan

_SCOPE = "-Users-alice-Code-projectx"
_DAY = [date(2026, 6, 10)]


class _Clock(date):
    @classmethod
    def today(cls) -> date:
        return _DAY[0]


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(merge_mod, "date", _Clock)
    _zone(monkeypatch, "UTC")
    _DAY[0] = date(2026, 6, 10)
    with storage.acting_as(RequestContext.system("cli")):
        yield
    monkeypatch.undo()
    time.tzset()


def _zone(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("TZ", name)
    time.tzset()


def _note(
    root: Path,
    name: str,
    written: datetime,
    *,
    bucket: str = "daily",
    extra: str = "",
    text: str = "",
) -> None:
    scope = root / "raw" / "auto-memory" / _SCOPE
    scope.mkdir(parents=True, exist_ok=True)
    path = scope / name
    line = f"bucket: {bucket}\n" if bucket else ""
    path.write_text(
        f"---\nname: {path.stem}\ntype: feedback\n{line}{extra}---\n\n"
        f"{text or f'Working on the Zephyr checklist, part {path.stem}.'}\n",
        encoding="utf-8",
    )
    os.utime(path, (written.timestamp(), written.timestamp()))


def _compile(root: Path, names: list[str], day: date, **kwargs: Any) -> str:
    """Compile one cluster of *names* on *day* and return the page's ``valid_until``."""
    _DAY[0] = day
    (root / "raw" / "_librarian-clusters.jsonl").write_text(
        json.dumps(
            {
                "cluster_id": "c-0001",
                "member_paths": [f"{_SCOPE}/{name}" for name in names],
                "centroid_score": 0.95,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    store = storage.open_facade(storage.load_config(root), root)
    (entry,) = merge_mod.merge_clusters_to_wiki(
        store,
        auto_memory_files=discover_auto_memory_files(
            store, reader=storage.content_reader_for(root, storage.load_config(root))
        ),
        **kwargs,
    )
    meta, _ = parse_frontmatter((root / "wiki" / entry.filename).read_text(encoding="utf-8"))
    return str(meta.get("valid_until", ""))


def _page(root: Path) -> Path:
    (page,) = (root / "wiki").glob("auto-*.md")
    return page


def _owner_sets(root: Path, until: str) -> None:
    """What an owner's edit of the page does: change or remove the date."""
    path = _page(root)
    text = re.sub(r"(?m)^valid_until:.*\n", "", path.read_text(encoding="utf-8"))
    if until:
        text = text.replace("bucket:", f"valid_until: '{until}'\nbucket:", 1)
    path.write_text(text, encoding="utf-8")


def _as_before_the_record(root: Path) -> None:
    """The page as an earlier version wrote it: no record of what was compiled when."""
    path = _page(root)
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    meta.pop("valid_until_derived", None)
    path.write_text(render_frontmatter(meta) + body, encoding="utf-8")


def _mid(day: int) -> datetime:
    return datetime(2026, 6, day, 10, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("bucket, first", [("daily", "2026-06-11"), ("weekly", "2026-06-17")])
def test_a_later_run_keeps_the_first_date(tmp_path: Path, bucket: str, first: str) -> None:
    names = ["feedback_a.md", "feedback_b.md"]
    for name in names:
        _note(tmp_path, name, _mid(10), bucket=bucket)

    for day in (10, 11, 20):
        assert _compile(tmp_path, names, date(2026, 6, day)) == first


def test_a_memory_written_later_moves_the_date(tmp_path: Path) -> None:
    _note(tmp_path, "feedback_a.md", _mid(10))
    assert _compile(tmp_path, ["feedback_a.md"], date(2026, 6, 10)) == "2026-06-11"

    _note(tmp_path, "feedback_b.md", _mid(15))
    names = ["feedback_a.md", "feedback_b.md"]

    assert _compile(tmp_path, names, date(2026, 6, 20)) == "2026-06-21"  # first compiled
    assert _compile(tmp_path, names, date(2026, 6, 27)) == "2026-06-21"


def test_a_weekly_memory_joining_a_daily_one_takes_a_week(tmp_path: Path) -> None:
    _note(tmp_path, "feedback_a.md", _mid(10))
    assert _compile(tmp_path, ["feedback_a.md"], date(2026, 6, 10)) == "2026-06-11"

    _note(tmp_path, "feedback_b.md", _mid(11), bucket="weekly")

    names = ["feedback_a.md", "feedback_b.md"]
    assert _compile(tmp_path, names, date(2026, 6, 11)) == "2026-06-18"


def test_a_corrected_start_date_shortens_the_page(tmp_path: Path) -> None:
    name = "feedback_a.md"
    _note(tmp_path, name, _mid(10))
    path = tmp_path / "raw" / "auto-memory" / _SCOPE / name
    text = path.read_text(encoding="utf-8")
    for start, expected in (("2026-06-15", "2026-06-16"), ("2026-06-12", "2026-06-13")):
        path.write_text(
            text.replace("bucket: daily", f"bucket: daily\nvalid_from: '{start}'"),
            encoding="utf-8",
        )
        assert _compile(tmp_path, [name], date(2026, 6, 10)) == expected


def test_a_rewound_compile_derives_its_own_date(tmp_path: Path) -> None:
    name = "feedback_a.md"
    _note(tmp_path, name, _mid(10))
    assert _compile(tmp_path, [name], date(2026, 6, 20)) == "2026-06-21"

    assert _compile(tmp_path, [name], date(2026, 6, 20), as_of=date(2026, 6, 12)) == "2026-06-13"


A, B = "feedback_a.md", "feedback_b.md"


def test_a_note_compiled_late_counts_from_that_compile(tmp_path: Path) -> None:
    _note(tmp_path, A, _mid(1))

    for day in (20, 21, 30):
        assert _compile(tmp_path, [A], date(2026, 6, day)) == "2026-06-21"


@pytest.mark.parametrize(
    "touched",
    [_mid(27), _mid(10).replace(year=1970), _mid(10).replace(year=2099)],
)
def test_a_file_time_never_moves_the_date(tmp_path: Path, touched: datetime) -> None:
    _note(tmp_path, A, _mid(10))
    assert _compile(tmp_path, [A], date(2026, 6, 10)) == "2026-06-11"

    _note(tmp_path, A, touched)  # the same text, copied or synced again

    assert _compile(tmp_path, [A], date(2026, 6, 28)) == "2026-06-11"


def _weekly(root: Path, text: str, written: int = 1) -> None:
    _note(root, A, _mid(written), bucket="weekly", text=text)


def test_a_memory_edited_each_week_stays(tmp_path: Path) -> None:
    for day, until in ((1, "2026-06-08"), (6, "2026-06-13"), (12, "2026-06-19")):
        _weekly(tmp_path, f"The Zephyr list as of the {day}th.")
        assert _compile(tmp_path, [A], date(2026, 6, day)) == until

    assert _compile(tmp_path, [A], date(2026, 6, 19)) == "2026-06-19"
    assert _compile(tmp_path, [A], date(2026, 6, 25)) == "2026-06-19"


@pytest.mark.parametrize(
    "first, later",
    [
        ("Ship it.\n\nTest it.", "Ship it."),  # a paragraph taken out
        ("Ship it.", "Ship it.\n\nTest it."),
    ],
)
def test_adding_or_removing_a_paragraph_is_an_edit(tmp_path: Path, first: str, later: str) -> None:
    _weekly(tmp_path, first)
    _compile(tmp_path, [A], date(2026, 6, 1))
    _weekly(tmp_path, later)

    assert _compile(tmp_path, [A], date(2026, 6, 6)) == "2026-06-13"


def test_ten_compiles_of_unchanged_notes_move_nothing(tmp_path: Path) -> None:
    _weekly(tmp_path, "# Zephyr\n\nShip it on [Tuesday](https://example.com).\n\n- one\n- two")
    _note(tmp_path, B, _mid(1), bucket="weekly", text="Test it.")
    names = [A, B]

    for day in range(1, 11):
        assert _compile(tmp_path, names[:: 1 if day % 2 else -1], date(2026, 6, day)) == (
            "2026-06-08"
        ), day


def _pointer(n: int) -> str:
    return pointer_text("pii", f"{n:032x}")


@pytest.mark.parametrize(
    "old, new, edited",
    [
        ("Ring 555-010-0177 now.", "Ring " + _pointer(12) + " now.", False),
        ("Ring " + _pointer(12) + " now.", "Ring 555-010-0177 now.", False),
        ("Ship it.[^src-1]", "Ship it.[^src-2]\n\n[^src-2]: a note", False),
        ("Ship it.\n\n<!-- checked -->", "## Plan\n\nShip   it.", False),
        ("Owner this week: [[alice]].", "Owner this week: [[bob]].", True),
        ("Owner: [[alice|her]].", "Owner: [[bob|her]].", True),
        ("Owner: [[alice]].", "Owner:  [[alice]].", False),
        ("```sh\n# port 80\nrun\n```", "```sh\n# port 81\nrun\n```", True),
        ("~~~\n\n# a\n\n~~~", "~~~\n\n# b\n\n~~~", True),
        ("````\n```\n# a\n```\n````", "````\n```\n# b\n```\n````", True),
        ("```\nrun\n# a", "```\nrun\n# b", True),  # never closed
        ("```html\n<!--\n# a\n-->\n```", "```html\n<!--\n# b\n-->\n```", True),
        ("```\n# a\n```", "# Plan\n\n```\n# a\n```\n\n# End", False),
        ("Go.\n\n<!--\n```\n-->\n\n# a", "Go.\n\n<!--\n```\n-->\n\n# b", False),
        ("```\nrun\n```\n\n# a", "```\nrun\n```\n\n# b", False),
        ("```\nrun.\n", "```\nrun.[^src-1]\n\n[^src-1]: a note", False),
        ("Go <!-- a --> on.", "Go <!-- b\n\nc --> on.", False),
        ("Go <!-- a", "Go <!-- b", True),
        ("Ship it on Monday.", "Ship it on Tuesday.", True),
    ],
)
def test_what_counts_as_an_edit(old: str, new: str, edited: bool) -> None:
    head = "## From `scope/feedback_a.md`\n\n"

    assert bool(merge_mod._edited_sections(head + old, head + new)) is edited


@pytest.mark.parametrize("mode", [["--merge-only"], [], ["--batch-mode"]])
def test_a_run_counts_an_edit_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: list[str]
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "invalid")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(librarian, "_full_compile_is_due", lambda *_a, **_k: True)
    root = tmp_path / "knowledge"
    init_knowledge_dir(root)
    _weekly(root, "The Zephyr list.")
    _cluster(root, [A])
    parser = argparse.ArgumentParser()
    add_run_subparser(parser.add_subparsers())
    args = ["run", "--knowledge-root", str(root), "--no-live-session-guard", *mode]

    for day, until, text in (
        (1, "2026-06-08", ""),
        (3, "2026-06-08", ""),
        (6, "2026-06-13", "The Zephyr list, longer."),
        (9, "2026-06-13", ""),
        (12, "2026-06-19", "The Zephyr list, longer still."),
        (20, "2026-06-19", ""),
    ):
        if text:
            _weekly(root, text)
        _DAY[0] = date(2026, 6, day)
        assert cmd_run(parser.parse_args(args)) == 0
        meta, _ = parse_frontmatter(_page(root).read_text(encoding="utf-8"))
        assert str(meta["valid_until"]) == until, day


@pytest.mark.parametrize(
    "old, new",
    [
        ("Ring {1} now.", "Ring {1} or {2} instead, and cancel the launch now."),
        ("Mail {1}, {2}.", "Mail {1}, {2}, {3}."),
        ("{1}", "{2}"),
        ("Door code {1}", "Door code is not needed, the door is open"),
        ("{1} is on call", "Nobody is on call"),
    ],
)
def test_an_edit_beside_a_pointer_counts(old: str, new: str) -> None:
    head = "## From `scope/feedback_a.md`\n\n"
    old, new = (t.format("", *map(_pointer, (1, 2, 3))) for t in (old, new))

    assert merge_mod._edited_sections(head + old, head + new)


def test_a_pointer_is_not_matched_to_text_that_stayed() -> None:
    page = "## From `scope/feedback_a.md`\n\nRoom 12.\n\n## From `scope/feedback_b.md`\n\n{}."

    assert merge_mod._edited_sections(page.format(_pointer(1)), page.format(_pointer(2)))


@pytest.mark.parametrize("tail", ["", ". The meeting moved."])
def test_many_pointers_are_compared_quickly(tail: str) -> None:
    head = "## From `scope/feedback_a.md`\n\n"
    plain = head + ", ".join(f"555-010-{n:04d}" for n in range(2000))
    marked = head + ", ".join(map(_pointer, range(2000)))
    started = time.monotonic()

    for one, other in ((marked, plain), (plain, marked), (marked, marked)):
        assert bool(merge_mod._edited_sections(one, other + tail)) is bool(tail)

    assert time.monotonic() - started < 5


def _sections(*texts: str) -> str:
    return "\n\n".join(f"## From `scope/note_{n}.md`\n\n{t}" for n, t in enumerate(texts))


_SHAPES = {
    "numbered": lambda n, value: f"Step {n}: ring {value} now.",
    "alike": lambda n, value: f"Ring {value} now.",
    "value first": lambda n, value: f"{value} is number {n}.",
    "nothing else": lambda n, value: f"{value}",
}


@pytest.mark.parametrize("shape", _SHAPES.values(), ids=list(_SHAPES))
@pytest.mark.parametrize("edit", [False, True], ids=["same", "edited"])
def test_a_comparison_takes_steps_in_proportion_to_the_note(
    monkeypatch: pytest.MonkeyPatch, shape: Any, edit: bool
) -> None:
    """Each paragraph has a value that became a pointer; the order of them is no edit."""
    steps = [0]
    compare = merge_mod._is_filled

    def counted(pieces: list[str], plain: str) -> bool:
        steps[0] += 1
        return compare(pieces, plain)

    monkeypatch.setattr(merge_mod, "_is_filled", counted)
    for count in (100, 1000):
        steps[0] = 0
        plain = [shape(n, f"555-010-{n:04d}") for n in range(count)]
        marked = [shape(n, _pointer(n)) for n in range(count)]
        marked = marked[count // 2 :] + marked[: count // 2]
        marked += ["The meeting moved."] if edit else []
        for one, other in ((plain, marked), (marked, plain)):
            old, new = (_sections("\n\n".join(texts)) for texts in (one, other))
            assert bool(merge_mod._edited_sections(old, new)) is edit
        assert steps[0] <= 8 * count


def test_a_text_made_to_be_slow_counts_as_an_edit_and_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps = [0]
    compare = merge_mod._is_filled

    def counted(pieces: list[str], plain: str) -> bool:
        steps[0] += len(plain)
        return compare(pieces, plain)

    monkeypatch.setattr(merge_mod, "_is_filled", counted)
    # Every whole word is in every paragraph, and the one that fits is looked at last.
    count = 2000
    plain = [f"call x555-010-0177-{n}" for n in range(count)]
    marked = [f"call x{_pointer(n)}-{n}" for n in reversed(range(count))]
    old, new = _sections("\n\n".join(plain)), _sections("\n\n".join(marked))

    assert merge_mod._edited_sections(old, new)
    assert steps[0] <= 100 * (len(old) + len(new))


@pytest.mark.parametrize(
    "old, new",
    [
        ("<!-- " * 20_000, "<!-- " * 20_000 + "x"),
        ("<!-- a -->" * 20_000 + "a", "<!-- a -->" * 20_000 + "b"),
        ("<!--\n" * 20_000 + "a", "<!--\n" * 20_000 + "b"),
        ("".join(f"{'`' * n}\n" for n in range(400, 2, -1)), "a"),
        ("```\n" * 20_000 + "a", "```\n" * 20_000 + "b"),
        ("\n " * 20_000 + "a", "\n " * 20_000 + "b"),
    ],
    ids=["unclosed", "one line", "lines", "fences", "many fences", "blank"],
)
def test_odd_marks_are_read_quickly(old: str, new: str) -> None:
    started = time.monotonic()

    assert merge_mod._edited_sections(_sections(old), _sections(new))

    assert time.monotonic() - started < 10  # more than 30 s before (athenaeum#4544)


def test_many_renamed_sections_are_compared_quickly() -> None:
    def page(name: str) -> str:
        return "\n\n".join(
            f"## From `scope/{name.format(_pointer(n))}_{n}.md`\n\nText {n}." for n in range(3000)
        )

    started = time.monotonic()
    old, new = page("old_{}"), page("new")
    assert not merge_mod._edited_sections(old, new)
    assert time.monotonic() - started < 10


def test_a_link_repointed_by_a_fold_moves_the_date_once(tmp_path: Path) -> None:
    """The fold writes the new name on the compiled page; the note keeps the old one."""
    _weekly(tmp_path, "Owner this week: [[alice]].")
    assert _compile(tmp_path, [A], date(2026, 6, 1)) == "2026-06-08"
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
    assert rewrite_inbound_wikilinks(store, ["alice"], "alice-liddell") == 1
    assert "[[alice-liddell]]" in _page(tmp_path).read_text(encoding="utf-8")

    assert _compile(tmp_path, [A], date(2026, 6, 3)) == "2026-06-10"
    for day in (4, 5, 9):
        assert _compile(tmp_path, [A], date(2026, 6, day)) == "2026-06-10", day


@pytest.mark.parametrize("key", ["excerpt", "claim"])
@pytest.mark.parametrize(
    "text, quoted",
    [
        ("Ship it.", "please ship it\n\n# on Monday\n\nthank you"),
        ("Open with <!-- and go on.", "use <!-- x --> here"),
        ("```\n# a\nrun", "first\n```\n# x"),
        ("It said:\n\n[^src-1]: **Source:** inferred\n\nand no more.", "one\n\ntwo"),
    ],
)
def test_a_source_with_several_lines_is_no_edit(
    tmp_path: Path, text: str, quoted: str, key: str
) -> None:
    """The page has its sources behind the last note, and they are no part of the note."""
    session = "11111111-2222-3333-4444-555555555555"
    extra = (
        f"originSessionId: {session}\nsources:\n  - session: {session}\n"
        f"    date: 2026-06-01\n    {key}: {json.dumps(quoted)}\n"
    )
    _note(tmp_path, A, _mid(1), bucket="weekly", text=text, extra=extra)
    assert _compile(tmp_path, [A], date(2026, 6, 1)) == "2026-06-08"
    assert quoted in _page(tmp_path).read_text(encoding="utf-8")
    for day in (3, 5):
        assert _compile(tmp_path, [A], date(2026, 6, day)) == "2026-06-08", day


@pytest.mark.parametrize(
    "old, new",
    [
        ("Owner this week: [[alice]].", "Owner this week: [[bob]]."),
        ("```sh\n# port 80\n```", "```sh\n# port 81\n```"),
    ],
)
def test_a_changed_link_or_code_comment_moves_the_date(
    tmp_path: Path, old: str, new: str
) -> None:
    _weekly(tmp_path, old)
    assert _compile(tmp_path, [A], date(2026, 6, 1)) == "2026-06-08"
    _weekly(tmp_path, new)
    for day in (3, 5):
        assert _compile(tmp_path, [A], date(2026, 6, day)) == "2026-06-10", day


@pytest.mark.parametrize(
    "header", ["scope/feedback_renamed.md", "scope-moved/feedback_a.md"]
)
def test_a_renamed_note_with_the_same_text_is_not_new(header: str) -> None:
    old = "## From `scope/feedback_a.md`\n\nShip it."

    assert not merge_mod._edited_sections(old, f"## From `{header}`\n\nShip it.")


def test_the_audit_sets_no_end_date_on_a_page_the_compile_left_open(tmp_path: Path) -> None:
    _note(tmp_path, A, _mid(1), bucket="", text="The office door.")
    _note(tmp_path, B, _mid(10))
    _compile(tmp_path, [A, B], date(2026, 6, 10))
    client = SimpleNamespace(
        messages=SimpleNamespace(
            create=lambda **_k: SimpleNamespace(
                content=[
                    SimpleNamespace(type="text", text='{"valid_until": {"value": "2026-06-12"}}')
                ],
                usage=SimpleNamespace(input_tokens=1, output_tokens=1),
            )
        )
    )
    store = _wiki_store(_page(tmp_path).parent)

    report = audit.build_audit_report(store, client=client, model="claude-haiku-4-5-20251001")
    assert report.audited[0].coordinate_fills["valid_until"] == "2026-06-12"  # the path is real
    audit.apply_audit_report(report, store)

    meta, _ = parse_frontmatter(_page(tmp_path).read_text(encoding="utf-8"))
    assert "valid_until" not in meta
    assert _compile(tmp_path, [A, B], date(2026, 6, 24)) == ""


def test_nothing_on_a_page_tests_a_guess_at_a_number_in_a_note(tmp_path: Path) -> None:
    pages = []
    for digit in "78":
        root = tmp_path / digit
        number = f"471{digit}"  # a value a reader may be refused
        _note(root, A, _mid(10), text=f"The Zephyr door code is {number}.")
        _note(root, B, _mid(10))
        for day in (10, 11):
            _compile(root, [A, B], date(2026, 6, day))
        pages.append(_page(root).read_text(encoding="utf-8").replace(number, "WITHHELD"))

    assert "WITHHELD" in pages[0]
    assert pages[0] == pages[1]


def test_a_note_that_repeats_another_does_not_move_the_date(tmp_path: Path) -> None:
    _note(tmp_path, A, _mid(10), text="The same words.")
    _note(tmp_path, B, _mid(10), text="The same words.")

    for day in (10, 11, 20):
        assert _compile(tmp_path, [A, B], date(2026, 6, day)) == "2026-06-11"


@pytest.mark.parametrize("bucket", ["daily", "weekly"])
def test_a_memory_with_no_end_leaves_the_page_without_one(tmp_path: Path, bucket: str) -> None:
    _note(tmp_path, A, _mid(1), bucket="")
    _note(tmp_path, B, _mid(10), bucket=bucket)

    for day in (10, 24):
        assert _compile(tmp_path, [A, B], date(2026, 6, day)) == ""


@pytest.mark.parametrize("unrecorded", [False, True])
def test_a_wrong_end_is_taken_off_the_page(tmp_path: Path, unrecorded: bool) -> None:
    _note(tmp_path, B, _mid(10))
    assert _compile(tmp_path, [B], date(2026, 6, 10)) == "2026-06-11"
    if unrecorded:
        _as_before_the_record(tmp_path)
    _note(tmp_path, A, _mid(1), bucket="")

    assert _compile(tmp_path, [A, B], date(2026, 6, 10)) == ""


@pytest.mark.parametrize("unrecorded", [False, True])
def test_an_owners_end_stays_on_a_page_that_would_have_none(
    tmp_path: Path, unrecorded: bool
) -> None:
    _note(tmp_path, A, _mid(1), bucket="")
    _note(tmp_path, B, _mid(10))
    _compile(tmp_path, [A, B], date(2026, 6, 10))
    _owner_sets(tmp_path, "2026-12-31")
    if unrecorded:
        _as_before_the_record(tmp_path)

    for day in (11, 12):
        assert _compile(tmp_path, [A, B], date(2026, 6, day)) == "2026-12-31"


@pytest.mark.parametrize("owners", ["2026-06-14", "2026-12-31", ""])
def test_what_an_owner_writes_on_the_page_stays(tmp_path: Path, owners: str) -> None:
    _note(tmp_path, A, _mid(10), bucket="weekly")
    assert _compile(tmp_path, [A], date(2026, 6, 10)) == "2026-06-17"
    _owner_sets(tmp_path, owners)

    for day in (12, 20, 30):
        assert _compile(tmp_path, [A], date(2026, 6, day)) == owners, day


def test_a_new_note_moves_an_owners_earlier_end(tmp_path: Path) -> None:
    _note(tmp_path, A, _mid(10), bucket="weekly")
    _compile(tmp_path, [A], date(2026, 6, 10))
    _owner_sets(tmp_path, "2026-06-12")
    _note(tmp_path, B, _mid(14), bucket="weekly")

    assert _compile(tmp_path, [A, B], date(2026, 6, 14)) == "2026-06-21"


def test_a_memory_relabelled_weekly_takes_a_week(tmp_path: Path) -> None:
    _note(tmp_path, A, _mid(10))
    assert _compile(tmp_path, [A], date(2026, 6, 10)) == "2026-06-11"
    _note(tmp_path, A, _mid(10), bucket="weekly")

    assert _compile(tmp_path, [A], date(2026, 6, 11)) == "2026-06-17"


def test_a_page_gets_its_date_when_the_memory_with_no_end_leaves(tmp_path: Path) -> None:
    _note(tmp_path, A, _mid(1), bucket="")
    _note(tmp_path, B, _mid(10))
    assert _compile(tmp_path, [A, B], date(2026, 6, 10)) == ""

    assert _compile(tmp_path, [B], date(2026, 6, 10)) == "2026-06-11"


def test_the_latest_date_of_the_winning_bucket_counts(tmp_path: Path) -> None:
    _note(tmp_path, A, _mid(1), bucket="weekly", extra="valid_until: '2026-06-05'\n")
    _note(tmp_path, B, _mid(4), bucket="weekly")

    assert _compile(tmp_path, [A, B], date(2026, 6, 4)) == "2026-06-11"


def test_an_earlier_page_keeps_its_date_until_a_note_is_new_to_it(tmp_path: Path) -> None:
    _note(tmp_path, A, _mid(10))
    _compile(tmp_path, [A], date(2026, 6, 10))
    _as_before_the_record(tmp_path)

    assert _compile(tmp_path, [A], date(2026, 6, 20)) == "2026-06-11"
    assert _compile(tmp_path, [A], date(2026, 6, 25)) == "2026-06-11"
    _note(tmp_path, B, _mid(10))
    assert _compile(tmp_path, [A, B], date(2026, 6, 26)) == "2026-06-27"


@pytest.mark.parametrize(
    "zone, stamp, expected",
    [
        ("Pacific/Auckland", "20260609T210000Z", "2026-06-11"),  # 09:00 on 10 June
        ("America/New_York", "20260611T010000Z", "2026-06-11"),  # 21:00 on 10 June
    ],
)
def test_a_stamped_name_is_read_as_the_local_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zone: str, stamp: str, expected: str
) -> None:
    _zone(monkeypatch, zone)
    name = f"{stamp}-deadbeef.md"
    _note(tmp_path, name, _mid(10))
    path = tmp_path / "raw" / "auto-memory" / _SCOPE / name

    assert merge_mod._raw_filename_anchor_date(path) + timedelta(days=1) == date.fromisoformat(
        expected
    )


@pytest.mark.parametrize(
    "zone, stamp, on_page",
    [
        ("Pacific/Auckland", "20260609T210000Z", "2026-06-10"),
        ("America/New_York", "20260611T010000Z", "2026-06-12"),
    ],
)
def test_a_page_dated_by_the_written_day_keeps_its_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zone: str, stamp: str, on_page: str
) -> None:
    _zone(monkeypatch, zone)
    name = f"{stamp}-deadbeef.md"
    _note(tmp_path, name, _mid(10))
    _compile(tmp_path, [name], date(2026, 6, 10))
    _as_before_the_record(tmp_path)
    _owner_sets(tmp_path, on_page)

    for day in (11, 12):
        assert _compile(tmp_path, [name], date(2026, 6, day)) == on_page


def _one_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    """A full run clusters the notes itself: give every note one vector, so that it makes
    the same cluster whatever embedder is installed."""
    monkeypatch.setattr(
        clusters,
        "_resolve_embeddings",
        lambda files, **_k: ({str(am.path): [1.0, 0.0] for am in files}, {}),
    )


@pytest.mark.parametrize("mode", [["--merge-only"], [], ["--batch-mode"]])
def test_three_runs_over_ten_days_keep_the_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: list[str]
) -> None:
    _one_cluster(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "invalid")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    # The weekly whole-corpus compile is due on every run here.
    monkeypatch.setattr(librarian, "_full_compile_is_due", lambda *_a, **_k: True)
    merged: list[str] = []
    real_row = merge_mod.merge_cluster_row

    def _row(*args: Any, **kwargs: Any) -> Any:
        merged.append("row")
        return real_row(*args, **kwargs)

    monkeypatch.setattr(merge_mod, "merge_cluster_row", _row)
    root = tmp_path / "knowledge"
    init_knowledge_dir(root)
    names = ["feedback_a.md", "feedback_b.md"]
    for name in names:
        _note(root, name, _mid(10))
    (root / "raw" / "_librarian-clusters.jsonl").write_text(
        json.dumps(
            {
                "cluster_id": "c-0001",
                "member_paths": [f"{_SCOPE}/{name}" for name in names],
                "centroid_score": 0.95,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    parser = argparse.ArgumentParser()
    add_run_subparser(parser.add_subparsers())
    args = ["run", "--knowledge-root", str(root), "--no-live-session-guard", *mode]

    for run, day in enumerate((10, 11, 20), start=1):
        _DAY[0] = date(2026, 6, day)
        assert cmd_run(parser.parse_args(args)) == 0
        (page,) = (root / "wiki").glob("auto-*.md")
        meta, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
        assert str(meta["valid_until"]) == "2026-06-11", day
        assert len(merged) >= run, "the page was not compiled again"


def _cluster(root: Path, names: list[str]) -> None:
    (root / "raw" / "_librarian-clusters.jsonl").write_text(
        json.dumps(
            {
                "cluster_id": "c-0001",
                "member_paths": [f"{_SCOPE}/{name}" for name in names],
                "centroid_score": 0.95,
            }
        )
        + "\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("mode", [["--merge-only"], [], ["--batch-mode"]])
def test_a_run_gives_a_memory_with_no_end_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: list[str]
) -> None:
    _one_cluster(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "invalid")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(librarian, "_full_compile_is_due", lambda *_a, **_k: True)
    root = tmp_path / "knowledge"
    init_knowledge_dir(root)
    _note(root, A, _mid(1), bucket="", text="The door code rule is permanent.")
    _note(root, B, _mid(10), bucket="weekly")
    _cluster(root, [A, B])
    parser = argparse.ArgumentParser()
    add_run_subparser(parser.add_subparsers())
    args = ["run", "--knowledge-root", str(root), "--no-live-session-guard", *mode]

    for day in (10, 24):
        _DAY[0] = date(2026, 6, day)
        assert cmd_run(parser.parse_args(args)) == 0
        meta, body = parse_frontmatter(_page(root).read_text(encoding="utf-8"))
        assert "permanent" in body
        assert "valid_until" not in meta, day


@pytest.mark.parametrize("permanent_first", [True, False])
@pytest.mark.parametrize("bucket", ["daily", "weekly"])
def test_a_fold_with_a_page_that_has_no_end_gives_none(
    tmp_path: Path, permanent_first: bool, bucket: str
) -> None:
    wiki = tmp_path / "wiki"
    names = ["aaa-example.md", "bbb-example.md"]
    if not permanent_first:
        names.reverse()
    _wiki_page(wiki, names[0], "The door code rule is permanent.\n")
    _wiki_page(wiki, names[1], "Red build this week.\n", bucket=bucket, valid_until="2026-06-17")
    init_git_repo(tmp_path)
    _scan(wiki)

    assert _approve(wiki, _proposal(wiki).id)["ok"]

    meta, body = parse_frontmatter((wiki / "aaa-example.md").read_text(encoding="utf-8"))
    if meta.get("status") == "folded":
        meta, body = parse_frontmatter((wiki / "bbb-example.md").read_text(encoding="utf-8"))
    assert "permanent" in body
    assert "valid_until" not in meta and "bucket" not in meta


def test_a_fold_of_two_dated_pages_takes_the_later_date(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _wiki_page(wiki, "aaa-example.md", "Door.\n", bucket="weekly", valid_until="2026-06-17")
    _wiki_page(wiki, "bbb-example.md", "Build.\n", bucket="weekly", valid_until="2026-06-20")
    init_git_repo(tmp_path)
    _scan(wiki)

    assert _approve(wiki, _proposal(wiki).id)["ok"]

    pages = [
        parse_frontmatter((wiki / name).read_text(encoding="utf-8"))[0]
        for name in ("aaa-example.md", "bbb-example.md")
    ]
    (merged,) = [meta for meta in pages if meta.get("status") != "folded"]
    assert str(merged["valid_until"]) == "2026-06-20"
    assert merged["bucket"] == "weekly"


def test_a_fold_of_two_compiled_pages_is_not_refused(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    for name, until in (("aaa-example.md", "2026-06-17"), ("bbb-example.md", "2026-06-20")):
        record = {"valid_until_derived": until}
        _wiki_page(wiki, name, f"{name} body.\n", bucket="weekly", valid_until=until, **record)
    init_git_repo(tmp_path)
    _scan(wiki)

    result = _approve(wiki, _proposal(wiki).id)

    assert result["ok"], result


@pytest.mark.parametrize("open_side", [0, 1])
def test_widening_over_a_side_with_no_dates_has_no_end(open_side: int) -> None:
    (dimension,) = [d for d in build_registry(None) if d.name == "valid-time"]
    metas: list[dict[str, Any]] = [{"valid_until": "2026-06-17"}, {"valid_until": "2026-06-17"}]
    metas[open_side] = {}

    widened = widen_dimension(dimension, *metas)

    assert widened is not None and widened[1] is None
