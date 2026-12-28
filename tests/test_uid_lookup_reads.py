# SPDX-License-Identifier: Apache-2.0
"""A look-up of one uid does not read every page or record, and does not hold others up.

Counts reads, not seconds. Every person and company here is invented.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from athenaeum import mcp_server, pii
from athenaeum.mcp_server import create_server
from athenaeum.recall_service import entity_read
from athenaeum.storage import content_reader_for

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

_PAGES = 12


class _Index:
    """An entity index that places the one uid at *page*."""

    def __init__(self, page: Path) -> None:
        self.page = page

    def get_by_uid(self, uid: str) -> Path:
        return self.page

    def pages_by_uid(self, uid: str) -> list[Path]:
        return [self.page]


@pytest.fixture()
def reads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Every file parsed as a contact record."""
    seen: list[Path] = []
    real = pii.read_bounce_record

    def counting(path: Path) -> dict[str, Any]:
        seen.append(Path(path))
        return real(path)

    monkeypatch.setattr(pii, "read_bounce_record", counting)
    return seen


def _wiki(tmp_path: Path, page_type: str) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for i in range(_PAGES):
        (wiki / f"u{i:02d}-entry.md").write_text(
            f"---\nuid: u{i:02d}\nname: Entry Number{i}\ntype: {page_type}\n"
            "emails:\n  - a@example.org\n---\n\nA short note.\n",
            encoding="utf-8",
        )
    return wiki


def test_a_uid_read_of_a_class_kept_in_the_wiki_scans_nothing(
    tmp_path: Path, store: StorageFacade, reads: list[Path]
) -> None:
    _wiki(tmp_path, "company")
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    out = json.loads(entity_read(store, "u07", page_class="company", cache_dir=cache))
    assert out["uid"] == "u07"
    assert len(reads) <= 1


def test_that_read_answers_as_it_did(tmp_path: Path, store: StorageFacade) -> None:
    """The page is still its own record: the same redactions, the same path."""
    _wiki(tmp_path, "person")
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    out = json.loads(entity_read(store, "u03", page_class="person", cache_dir=cache))
    record = pii.resolve_contact_record_for_uid(tmp_path / "wiki", "u03")
    assert record is not None
    _, redactions, _ = pii.assemble_excluded_read(
        record, {"uid": "u03"}, pii.read_bounce_record(record), surface_class="person"
    )
    assert [r["field"] for r in out["redactions"]] == [r.field for r in redactions]
    assert str(record) in json.dumps(out)


def test_a_page_in_a_subfolder_of_the_records_root_is_still_its_record(
    tmp_path: Path, store: StorageFacade
) -> None:
    nested = tmp_path / "wiki" / "team" / "u1.md"
    nested.parent.mkdir(parents=True)
    nested.write_text(
        "---\nuid: u1\nname: Nested Entry\ntype: person\nemails:\n  - a@example.org\n---\n",
        encoding="utf-8",
    )
    read = pii.read_entity(
        store,
        None,
        "u1",
        reader=content_reader_for(tmp_path, None),
        surface_class="person",
        entity_index=_Index(nested),
    )
    assert read is not None and read.contact_record_path == nested


def test_a_page_outside_the_records_root_is_not_taken_as_a_record(
    tmp_path: Path, store: StorageFacade
) -> None:
    outside = tmp_path / "elsewhere" / "u1.md"
    outside.parent.mkdir(parents=True)
    (tmp_path / "wiki").mkdir()
    outside.write_text(
        "---\nuid: u1\nname: Outside Entry\ntype: person\nemails:\n  - a@example.org\n---\n",
        encoding="utf-8",
    )
    read = pii.read_entity(
        store,
        None,
        "u1",
        reader=content_reader_for(tmp_path, None),
        surface_class="person",
        entity_index=_Index(outside),
    )
    assert read is not None and read.contact_record_path is None


@pytest.mark.parametrize("marked", ["a-first.md", "b-second.md"])
def test_a_second_page_with_the_uid_is_read_for_the_mark_and_the_warning(
    tmp_path: Path, store: StorageFacade, marked: str, caplog: pytest.LogCaptureFixture
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for filename in ("a-first.md", "b-second.md"):
        mark = "do_not_email: true\n" if filename == marked else ""
        (wiki / filename).write_text(
            f"---\nuid: u1\nname: {filename}\ntype: person\n{mark}---\n", encoding="utf-8"
        )
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    out = json.loads(entity_read(store, "u1", page_class="person", cache_dir=cache))
    assert out["do_not_email"]["marked"] is True
    assert "resolves to 2 contact records" in caplog.text


@pytest.mark.parametrize("marked", ["aa.md", "u1-n.md"])
def test_a_page_named_for_the_uid_does_not_hide_a_second_one(
    tmp_path: Path, store: StorageFacade, marked: str, caplog: pytest.LogCaptureFixture
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for filename in ("aa.md", "u1-n.md"):
        mark = "do_not_email: true\n" if filename == marked else ""
        (wiki / filename).write_text(
            f"---\nuid: u1\nname: {filename}\ntype: person\n{mark}---\n", encoding="utf-8"
        )
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    for _ in ("cold", "warm"):
        caplog.clear()
        out = json.loads(entity_read(store, "u1", page_class="person", cache_dir=cache))
        assert out["do_not_email"]["marked"] is True
        assert "resolves to 2 contact records" in caplog.text
    read = pii.read_entity(
        store,
        None,
        "u1",
        reader=content_reader_for(tmp_path, None),
        surface_class="person",
        cache_dir=cache,
    )
    assert read is not None and read.do_not_email.marked


def test_a_held_read_entity_does_not_hold_up_recall(
    tmp_path: Path, store: StorageFacade, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastmcp import Client

    _wiki(tmp_path, "company")
    started, release = threading.Event(), threading.Event()

    def held(*args: Any, **kwargs: Any) -> str:
        started.set()
        release.wait(30)
        return "{}"

    monkeypatch.setattr(mcp_server, "entity_read", held)
    server = create_server(
        store,
        cache_dir=tmp_path.with_name(tmp_path.name + "-cache"),
        search_backend="keyword",
    )

    async def go() -> None:
        async with Client(server) as client:
            slow = asyncio.create_task(
                client.call_tool("read_entity", {"uid": "u01", "entity_class": "company"})
            )
            assert await asyncio.to_thread(started.wait, 30)
            quick = await asyncio.wait_for(client.call_tool("recall", {"query": "Number3"}), 30)
            assert not slow.done()
            assert "Number3" in quick.content[0].text
            release.set()
            await slow

    try:
        asyncio.run(go())
    finally:
        release.set()
