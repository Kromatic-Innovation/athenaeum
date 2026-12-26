# SPDX-License-Identifier: Apache-2.0
"""A missing registry folder warns; an unusably identified page stays indexed (athenaeum#4190)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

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


@pytest.mark.parametrize(
    "odd",
    [
        "uid:", "uid: 2024-01-02", "uid: true", "uid: 0.0", "uid: .nan", "uid: [a]",
        "uid: u2\naliases:", "uid: u2\naliases: 3", "uid: u2\naliases: [3]",
        "uid: u2\naliases: [2024-01-02]", "uid: u2\naliases: [[a]]",
    ],
)
def test_a_page_with_an_unusable_identity_stays_in_the_index(tmp_path: Path, odd: str) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "bad.md").write_text(f"---\n{odd}\nname: Bad Person\ntype: person\n---\n")
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)

    index = storage.load_entity_index(store, reader=store.content_reader())
    PersonRegistry(wiki)

    assert index.lookup("Bad Person") is not None


def test_a_plain_text_alias_is_one_alias(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "p.md").write_text("---\nuid: u1\nname: Robert\ntype: person\naliases: Bobby\n---\n")
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)

    index = storage.load_entity_index(store, reader=store.content_reader())

    assert index.lookup("Bobby") is not None
    assert index.lookup("B") is None


def test_each_unusable_page_is_warned_about_once_and_counted_per_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "good.md").write_text("---\nuid: u1\nname: Good Person\ntype: person\n---\n")
    (wiki / "bad.md").write_text("---\nuid:\nname: Bad Person\ntype: person\n---\n")
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
    caplog.set_level(logging.WARNING, logger="athenaeum")

    for _twice in range(2):
        storage.load_entity_index(store, reader=store.content_reader())
        PersonRegistry(wiki)

    assert caplog.text.count("has no usable value") == 1
    assert models.blank_identity_pages() == 1
    models.reset_blank_identity_pages()
    assert models.blank_identity_pages() == 0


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
    assert "pages_with_unusable_identity=1" in caplog.text


@pytest.mark.parametrize("surface_uid", ["", "uid: s1\n"], ids=["no-uid", "uid"])
def test_a_surface_page_does_not_make_a_wiki_name_ambiguous(
    tmp_path: Path, surface_uid: str
) -> None:
    (tmp_path / "athenaeum.yaml").write_text(
        "storage:\n  adapters:\n    shared: {backing_store: markdown, surface_root: shared}\n"
    )
    for folder, uid_line in (("wiki", "uid: w1\n"), ("shared", surface_uid)):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / f"{folder}.md").write_text(
            f"---\n{uid_line}name: Same Name\ntype: concept\n---\n"
        )
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
    surfaces = (SimpleNamespace(prefix="shared", root=tmp_path / "shared"),)

    index = storage.load_entity_index(store, surfaces, reader=store.content_reader())

    entry = index.lookup("Same Name")
    assert entry is not None and entry.uid == "w1"
