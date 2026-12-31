# SPDX-License-Identifier: Apache-2.0
"""A short-lived memory expires on local days and its date does not creep (athenaeum#4538)."""

from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import athenaeum.librarian as librarian
import athenaeum.merge as merge_mod
from athenaeum import storage
from athenaeum._cmd_run import add_run_subparser, cmd_run
from athenaeum.init import init_knowledge_dir
from athenaeum.intake import discover_auto_memory_files
from athenaeum.models import parse_frontmatter
from athenaeum.request_context import RequestContext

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


def _note(root: Path, name: str, written: datetime, *, bucket: str = "daily") -> None:
    scope = root / "raw" / "auto-memory" / _SCOPE
    scope.mkdir(parents=True, exist_ok=True)
    path = scope / name
    path.write_text(
        f"---\nname: {path.stem}\ntype: feedback\nbucket: {bucket}\n---\n\n"
        f"Working on the Zephyr checklist, part {path.stem}.\n",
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
    return str(meta["valid_until"])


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

    assert _compile(tmp_path, names, date(2026, 6, 20)) == "2026-06-16"
    assert _compile(tmp_path, names, date(2026, 6, 27)) == "2026-06-16"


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


def test_an_unreadable_file_time_keeps_the_page_date() -> None:
    am: Any = SimpleNamespace(
        path=Path("/nowhere/feedback_a.md"), bucket="daily", valid_from="", valid_until=""
    )
    floor, moved = merge_mod._expiry_bounds(am, [am], "2026-06-21")
    entry: Any = SimpleNamespace(
        filename="auto-zephyr.md",
        valid_until="2026-06-21",
        valid_until_floor=floor,
        valid_until_moved=moved,
    )
    page = b"---\nvalid_until: '2026-06-11'\n---\n"

    merge_mod._keep_page_bound(
        entry, SimpleNamespace(pages=SimpleNamespace(read=lambda _name: page))
    )

    assert entry.valid_until == "2026-06-11"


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
    am: Any = SimpleNamespace(
        path=Path(f"{stamp}-deadbeef.md"), bucket="daily", valid_from="", valid_until=""
    )
    derived = merge_mod._derive_page_valid_until(am)
    floor, moved = merge_mod._expiry_bounds(am, [am], derived)
    entry: Any = SimpleNamespace(
        filename="auto-zephyr.md",
        valid_until=derived,
        valid_until_floor=floor,
        valid_until_moved=moved,
    )
    page = f"---\nvalid_until: '{on_page}'\n---\n".encode()
    view: Any = SimpleNamespace(pages=SimpleNamespace(read=lambda _name: page))

    merge_mod._keep_page_bound(entry, view)

    assert entry.valid_until == on_page


@pytest.mark.parametrize("mode", [["--merge-only"], [], ["--batch-mode"]])
def test_three_runs_over_ten_days_keep_the_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: list[str]
) -> None:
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
