# SPDX-License-Identifier: Apache-2.0
"""``athenaeum privacy prune``: a private record goes when nothing points to it (athenaeum#4516).

Every person and address here is invented.
"""

from __future__ import annotations

import gzip
import json
import os
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.cli import main
from athenaeum.config import resolve_unused_record_days
from athenaeum.privacy_rules import default_rule
from athenaeum.storage.cards import Cards
from athenaeum.storage.loading import load_config
from athenaeum.storage.markers import render_vault_record
from athenaeum.storage.value_key import ValueKey
from athenaeum.storage.withheld import STATE_OWNER_SAID, STATE_UNSURE, HeldIn
from tests.privacy_support import (
    MAPPED,
    UNMAPPED,
    Model,
    compile_store,
    note,
    opened,
    page,
    seed,
)
from tests.test_privacy_questions import HISTORY

EMAIL = "robin.moss@home.example.com"
FIRST = "bbbb0001-robin-moss.md"
SECOND = "bbbb0002-larkspur-press.md"
START = datetime(2030, 1, 1, tzinfo=timezone.utc)
LATER = START + timedelta(days=40)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ATHENAEUM_UNUSED_RECORD_DAYS", "ATHENAEUM_UNDO_WINDOW_DAYS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return seed(tmp_path / "k", UNMAPPED, pages={})


def make(root: Path, value: str = EMAIL, **kwargs: Any) -> tuple[str, Path]:
    """A card for *value*: its pointer and its file."""
    with opened(root) as store:
        config = load_config(root)
        cards = Cards(
            store, config, default_rule(), ValueKey(b"k" * 32, stored=True), field="emails"
        )
        kwargs = {"page": "bbbb0001", "rule_field": "emails", "state": STATE_UNSURE, **kwargs}
        card = cards.put(value, **kwargs)
    (path,) = root.rglob(f"sensitivity/*/{card.record_id}.md")
    return card.pointer, path


def write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def wiki_page(root: Path, pointer: str, name: str = FIRST) -> Path:
    return write(root, f"wiki/{name}", page(name[:8], "person", "Robin Moss", pointer))


def prune(root: Path, now: datetime = START, apply: bool = True) -> storage.UnusedRecords:
    with opened(root) as store:
        config = load_config(root)
        return storage.clean_unused_records(
            store,
            config,
            apply=apply,
            wait_days=resolve_unused_record_days(config),
            now=now,
        )


def state_files() -> list[Path]:
    return list(Path(os.environ["ATHENAEUM_CACHE_DIR"]).glob("unused-records-*.json"))


def gone_after_wait(root: Path, record: Path) -> bool:
    prune(root, START)
    prune(root, LATER)
    return not record.exists()


# --- deleted, renamed, restored, shared ---


def test_the_record_of_a_deleted_page_is_removed_after_the_wait(root: Path) -> None:
    pointer, record = make(root)
    wiki_page(root, pointer).unlink()
    prune(root, START)
    assert record.exists()
    result = prune(root, LATER)
    assert (result.removed, record.exists()) == (1, False)
    again = prune(root, LATER)
    assert (again.records, again.problems) == (0, [])


def test_the_index_says_the_removed_record_is_gone(root: Path) -> None:
    pointer, record = make(root)
    assert gone_after_wait(root, record)
    new_pointer, _ = make(root)
    assert new_pointer != pointer


def test_a_record_is_kept_until_the_wait_is_over(root: Path) -> None:
    _, record = make(root)
    prune(root, START)
    result = prune(root, START + timedelta(days=29))
    assert (result.unused, result.ready, record.exists()) == (1, 0, True)


def test_the_wait_is_never_shorter_than_the_undo_window() -> None:
    config = {"librarian": {"unused_record_days": 2, "undo_window_days": 9}}
    assert resolve_unused_record_days(config) == 9


def test_a_renamed_page_keeps_the_record(root: Path) -> None:
    pointer, record = make(root)
    first = wiki_page(root, pointer)
    prune(root, START)
    first.rename(root / "wiki" / "bbbb0001-robin-renamed.md")
    result = prune(root, LATER)
    assert (result.in_use, record.exists()) == (1, True)


def test_a_page_that_comes_back_by_sync_starts_the_wait_again(root: Path) -> None:
    pointer, record = make(root)
    prune(root, START)  # marked
    back = wiki_page(root, pointer)
    prune(root, START + timedelta(days=1))
    back.unlink()
    result = prune(root, LATER)
    assert (result.ready, result.unused, record.exists()) == (0, 1, True)


def test_a_deleted_page_in_the_undo_area_keeps_the_record_and_comes_back(root: Path) -> None:
    pointer, record = make(root)
    wiki_page(root, pointer)
    with opened(root) as store, storage.undo_filed() as filed:
        store.pages.delete(FIRST)
    held = prune(root, LATER)
    assert (held.in_use, record.exists()) == (1, True)
    with opened(root) as store:
        storage.restore_undo(store, filed.ids[0])
    assert pointer in (root / "wiki" / FIRST).read_text(encoding="utf-8")


def test_a_page_that_comes_back_between_the_two_readings_keeps_the_record(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage import unused_records

    pointer, record = make(root)
    prune(root, START)  # marked
    read_places, readings = unused_records._one_reading, []

    def one_reading(*args: Any) -> Any:
        found = read_places(*args)
        readings.append(found[1].in_use)
        wiki_page(root, pointer)  # a sync puts it back after this reading
        return found

    monkeypatch.setattr(unused_records, "_one_reading", one_reading)
    result = prune(root, LATER)
    assert (readings, result.removed, record.exists()) == ([0, 1], 0, True)


def test_two_pages_that_share_a_value(root: Path) -> None:
    pointer, record = make(root)
    first, second = wiki_page(root, pointer), wiki_page(root, pointer, SECOND)
    first.unlink()
    prune(root, START)
    prune(root, LATER)
    assert record.exists()
    second.unlink()
    prune(root, LATER + timedelta(days=1))
    prune(root, LATER + timedelta(days=41))
    assert not record.exists()


# --- every place that can hold a pointer ---

PLACES = [
    "wiki/people/nested.md",
    "wiki/_notes-sidecar.md",
    "wiki/_privacy_clears.jsonl",
    "wiki/.hidden.md",
    "wiki/_pending_questions.md",
    "wiki/_pending_questions_archive.md",
    "wiki/_pending_merges.md",
    "wiki/_pending_merges_archive.md",
    "wiki/_deferred_work.md",
    "wiki/_quarantine/held.md",
    "raw/sessions/note.md",
    "raw/auto-memory/scope/memory.md",
    "excluded/other.md",
    "excluded/_attribution/suspects/parked.md",
]


@pytest.mark.parametrize("place", PLACES)
def test_a_pointer_in_this_place_keeps_the_record(root: Path, place: str) -> None:
    pointer, record = make(root)
    write(root, place, f"# a file\n\n{pointer}\n")
    assert not gone_after_wait(root, record)


def test_a_pointer_in_a_private_store_keeps_the_record(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED, pages={})
    pointer, record = make(root)
    write(root, "vault/people/robin.md", pointer)
    assert not gone_after_wait(root, record)


@pytest.mark.parametrize("kind", ["pending_batches.json", "note-cards/a.json", "_drops.jsonl"])
def test_a_pointer_in_a_local_file_keeps_the_record(root: Path, kind: str) -> None:
    pointer, record = make(root)
    write(Path(os.environ["ATHENAEUM_CACHE_DIR"]), kind, json.dumps({"text": pointer}))
    assert not gone_after_wait(root, record)


@pytest.mark.parametrize(
    "shape",
    [
        lambda p: p.replace("] ", "]\n"),
        lambda p: p[: p.index(":contact") + 40],
        lambda p: p[:30] + "\n  " + p[30:],
        lambda p: p[p.index(":", 11) + 1 :][:32].upper(),
    ],
    ids=["plain", "cut-short", "wrapped", "bare-id"],
)
def test_a_mangled_pointer_still_counts(root: Path, shape: Any) -> None:
    pointer, record = make(root)
    write(root, "wiki/broken.md", shape(pointer))
    assert not gone_after_wait(root, record)


def test_a_record_that_a_kept_record_names_is_kept(root: Path) -> None:
    inner, inner_record = make(root)
    outer, _ = make(root, f"a note with {inner}")
    wiki_page(root, outer)
    assert not gone_after_wait(root, inner_record)


def test_the_record_of_a_sensitivity_class_is_covered(root: Path) -> None:
    record_id = "ab" * 16
    text = render_vault_record(
        record_id=record_id, sensitivity_class="health", source_ref="raw:x", value="example"
    )
    record = write(root, f"excluded/sensitivity/health/{record_id}.md", text)
    assert gone_after_wait(root, record)


# --- a contact record ---


def test_a_record_a_contact_record_points_to_is_kept(root: Path) -> None:
    pointer, record = make(root)
    write(root, "excluded/robin.md", f"---\nuid: bbbb0001\nemails:\n- '{pointer}'\n---\n")
    assert not gone_after_wait(root, record)


def test_a_record_that_names_a_contact_record_with_the_value_is_kept(root: Path) -> None:
    write(root, "excluded/robin.md", f"---\nuid: bbbb0001\nemails:\n- {EMAIL}\n---\n")
    held = HeldIn(
        uid="bbbb0001", field="emails", key="x", location="excluded", record="robin.md"
    )
    _, record = make(root, held_in=held)
    prune(root, START)
    result = prune(root, LATER)
    assert (result.held_elsewhere, record.exists()) == (1, True)


def test_an_answer_that_waits_keeps_the_record(root: Path) -> None:
    _, record = make(root, state=STATE_OWNER_SAID)
    assert not gone_after_wait(root, record)


# --- what cannot be read ---


def _bad_bytes(root: Path) -> None:
    (root / "wiki" / "bad.md").write_bytes(b"\xff\xfe broken")


def _broken_link(root: Path) -> None:
    (root / "wiki" / "away").symlink_to(root / "nowhere")


def _packed_undo(root: Path) -> None:
    folder = Path(os.environ["ATHENAEUM_CACHE_DIR"]) / "undo"
    folder.mkdir(parents=True, exist_ok=True)
    head = json.dumps({"ref": None, "path": "/x/page.md"}).encode()
    (folder / "000000000000001-0000000a.undo").write_bytes(head + b"\n" + gzip.compress(b"x"))


def _stand_in(root: Path) -> None:
    write(root, "wiki/.page.md.icloud", "x")


@pytest.mark.parametrize("spoil", [_bad_bytes, _broken_link, _packed_undo, _stand_in])
def test_a_place_that_cannot_be_read_removes_nothing(root: Path, spoil: Any) -> None:
    _, record = make(root)
    prune(root, START)
    spoil(root)
    result = prune(root, LATER)
    assert (bool(result.problems), result.removed, record.exists()) == (True, 0, True)


@pytest.fixture
def unlistable(root: Path) -> Iterator[None]:
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    folder = root / "raw" / "shut"
    folder.mkdir()
    folder.chmod(0)
    yield
    folder.chmod(0o700)


def test_a_folder_that_cannot_be_listed_writes_no_mark(root: Path, unlistable: None) -> None:
    make(root)
    prune(root, START)
    assert state_files() == []


def test_a_private_location_that_is_away_removes_nothing(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED, pages={})
    _, record = make(root)
    write(root, "vault/other.md", "x")
    prune(root, START)
    (root / "vault").rename(tmp_path / "unplugged")
    result = prune(root, LATER)
    assert (bool(result.problems), result.removed) == (True, 0)


def test_a_private_folder_that_is_empty_now_removes_nothing(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED, pages={})
    _, record = make(root)
    other = write(root, "vault/people/other.md", "x")
    prune(root, START)
    other.unlink()
    result = prune(root, LATER)
    assert (bool(result.problems), result.removed) == (True, 0)


# --- the command ---


def test_a_dry_run_writes_nothing(root: Path) -> None:
    _, record = make(root)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    result = prune(root, LATER, apply=False)
    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert (result.unused, after == before, state_files()) == (1, True, [])


@pytest.mark.parametrize("flags", [[], ["--apply"], ["--json"]])
def test_the_command_prints_counts_and_no_value(
    root: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, flags: Any
) -> None:
    pointer, record = make(root)
    code = main(["privacy", "prune", "--path", str(root), *flags])
    said = capsys.readouterr()
    text = said.out + said.err + caplog.text
    assert (code, EMAIL in text, record.stem in text) == (0, False, False)


def test_the_command_exits_1_and_names_no_file_when_something_cannot_be_read(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make(root)
    write(root, "wiki/robin-secret-name.md.icloud", "x")
    code = main(["privacy", "prune", "--path", str(root), "--apply"])
    said = capsys.readouterr()
    assert (code, "robin-secret-name" in said.out + said.err) == (1, False)


@pytest.mark.parametrize("config", [UNMAPPED, MAPPED, HISTORY], ids=["un", "mapped", "git"])
@pytest.mark.parametrize("says", ["match", "unsure"])
def test_a_record_a_run_made_goes_when_its_page_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, says: str, config: dict[str, Any]
) -> None:
    """Nothing athenaeum itself writes beside a record keeps it, once the page, the question
    about it and the undo copies are gone."""
    root = seed(tmp_path / "k", config, pages={})
    note(root, 0, page("bbbb0003", "company", "Moss", f"Write to {EMAIL} on weekdays."))
    compile_store(root, Model({EMAIL: says}), monkeypatch)
    (record,) = root.rglob("sensitivity/contact-details/*.md")
    # A matched value is also on a contact record: such a record of it is kept.
    held = "held_in:" in record.read_text(encoding="utf-8")
    (written,) = (root / "wiki").glob("bbbb0003*.md")
    assert record.stem in written.read_text(encoding="utf-8")
    written.unlink()
    (root / "wiki" / "_pending_questions.md").unlink(missing_ok=True)
    # A value parked for a person's contact record is still needed: dismiss it too.
    for suspect in root.rglob("_attribution/suspects/*.md"):
        suspect.unlink()
    with opened(root):
        storage.purge_undo(now=(datetime.now(tz=timezone.utc) + timedelta(days=30)).timestamp())
    prune(root, START)
    result = prune(root, LATER)
    assert (result.problems, result.removed, result.held_elsewhere) == ([], 1 - held, int(held))


def test_a_half_written_undo_copy_is_read_and_left_there(root: Path) -> None:
    pointer, record = make(root)
    folder = Path(os.environ["ATHENAEUM_CACHE_DIR"]) / "undo"
    head = json.dumps({"ref": None, "path": "/x/page.md"}).encode()
    temp = write(folder, ".000000000000001-0000000a.undo.123." + "a" * 32, "")
    temp.write_bytes(head + b"\n" + pointer.encode())
    assert (gone_after_wait(root, record), temp.exists()) == (False, True)
