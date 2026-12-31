# SPDX-License-Identifier: Apache-2.0
"""The person-hint consult applies the athenaeum#4511 rule too.

With a person registry it runs before tier 1 and takes the page over, so the
pipeline needs the rule here as well. All names are invented.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from athenaeum.compile_file import process_one
from athenaeum.identity_resolution import match_person_mentions
from athenaeum.models import TokenUsage
from athenaeum.person_registry import PersonRegistry
from tests.store_support import wiki_index, wiki_store
from tests.test_4511_first_name_mentions import _page, _QueuedClient, _raw


def _hinted(wiki: Path, text: str, reader) -> list[str]:
    index = wiki_index(wiki, reader=reader)
    found = match_person_mentions(_raw(text, reader), wiki_store(wiki), index, PersonRegistry(wiki))
    return sorted(e.name for e in found)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Alex Longname called.", ["Alex Longname"]),
        ("alex longname called.", ["Alex Longname"]),
        ("Alex Other called.", []),
        ("From: Alex Other <alex@example.com>", []),
        ("Robin Alex and Sam-Alex Other.", []),
        ("Alex Longname was there. Alex spoke.", ["Alex", "Alex Longname"]),
    ],
)
def test_hints(tmp_path: Path, content_reader, text: str, expected: list[str]) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaaa0001", "Alex")
    _page(wiki, "aaaa0002", "Alex Longname")
    assert _hinted(wiki, text, content_reader) == expected


def test_each_skipped_hint_is_logged_without_note_text(
    tmp_path: Path, content_reader, caplog: pytest.LogCaptureFixture
) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaaa0001", "Alex")
    caplog.set_level(logging.INFO)
    _hinted(wiki, "Alex Zyxwv called.", content_reader)
    (line,) = [r.getMessage() for r in caplog.records if "athenaeum#4511" in r.getMessage()]
    assert "beside another name word" in line
    assert "aabb0011" in line
    assert "Zyxwv" not in line


def test_single_note_path_with_a_registry(tmp_path: Path, content_reader) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaaa0001", "Alex")
    before = (wiki / "aaaa0001.md").read_bytes()
    client = _QueuedClient([json.dumps([])])

    result = process_one(
        _raw("Alex Other joined. Alex Other leads support.", content_reader),
        wiki_index(wiki, reader=content_reader),
        wiki_store(wiki),
        client,
        ["person"],
        ["active"],
        ["internal"],
        usage=TokenUsage(),
        person_registry=PersonRegistry(wiki),
    )

    assert len(client.calls) == 1
    assert "aaaa0001" not in client.calls[0]["messages"][0]["content"]
    assert result.person_hint_decisions == []
    assert (wiki / "aaaa0001.md").read_bytes() == before
