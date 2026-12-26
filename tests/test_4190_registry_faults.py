# SPDX-License-Identifier: Apache-2.0
"""A missing registry folder warns, and a page with a blank identity is skipped (athenaeum#4190)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from athenaeum import models, storage
from athenaeum.person_registry import PersonRegistry
from athenaeum.request_context import RequestContext


@pytest.fixture(autouse=True)
def _as_the_cli() -> Iterator[None]:
    models.reset_blank_identity_pages()
    with storage.acting_as(RequestContext.system("cli")):
        yield
    models.reset_blank_identity_pages()


def test_a_registry_folder_that_does_not_exist_is_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="athenaeum")

    assert len(PersonRegistry(tmp_path / "nowhere")) == 0

    assert "does not exist: 0 people" in caplog.text


@pytest.mark.parametrize("blank", ["uid:", "uid: u2\naliases:", "uid: u2\naliases: 3"])
def test_a_page_with_a_blank_identity_is_skipped_and_counted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, blank: str
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "good.md").write_text("---\nuid: u1\nname: Good Person\ntype: person\n---\n")
    (wiki / "bad.md").write_text(f"---\n{blank}\nname: Bad Person\ntype: person\n---\n")
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
    caplog.set_level(logging.WARNING, logger="athenaeum")

    index = storage.load_entity_index(store, reader=store.content_reader())
    registry = PersonRegistry(wiki)

    assert index.lookup("Good Person") is not None
    assert index.lookup("Bad Person") is None
    assert registry.get_by_uid("u1") is not None
    assert len(registry) == 1
    assert models.blank_identity_pages() == 1
    assert "has no value" in caplog.text


def test_a_run_over_a_blank_identity_page_finishes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum.librarian import run

    (tmp_path / "wiki").mkdir()
    (tmp_path / "wiki" / "bad.md").write_text("---\nuid:\nname: Bad Person\ntype: person\n---\n")
    (tmp_path / "raw" / "sessions").mkdir(parents=True)
    raw = tmp_path / "raw" / "sessions" / "20240410T120000Z-aabbccdd.md"
    raw.write_text("Met somebody.\n")
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
    caplog.set_level(logging.INFO, logger="athenaeum")

    code = run(raw_store=store, wiki_store=store, store=store, dry_run=True)

    assert code == 0
    assert "pages_skipped_blank_identity=1" in caplog.text
