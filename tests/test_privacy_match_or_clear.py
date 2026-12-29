# SPDX-License-Identifier: Apache-2.0
"""A librarian run settles each flagged value: match or clear (athenaeum#3999)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.models import parse_frontmatter
from athenaeum.storage.markers import POINTER_RE
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    GENERAL_EMAIL,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    UNMAPPED,
    compile_store,
    files_holding,
    ledger_rows,
    note,
    opened,
    seed,
    text_of,
    two_notes,
    two_page_model,
)

TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])


@TRANSPORTS
def test_match_moves_the_value_and_clear_leaves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    two_notes(root)
    model = two_page_model()

    assert compile_store(root, model, monkeypatch, batch=batch) == 0

    person, company = text_of(root, PERSON_PAGE), text_of(root, COMPANY_PAGE)
    assert PRIVATE_EMAIL not in person
    pointer = POINTER_RE.search(person)
    assert pointer is not None and pointer.group(1) == "contact-details"
    assert f"Her personal address is {pointer.group(0)} (home)." in person
    assert f"General enquiries go to {GENERAL_EMAIL} on weekdays." in company

    records = [
        parse_frontmatter(p.read_text(encoding="utf-8"))[0] for p in (root / "vault").glob("*.md")
    ]
    assert [(r["uid"], r["emails"]) for r in records] == [(PERSON_UID, [PRIVATE_EMAIL])]

    (row,) = ledger_rows(root)
    assert (row["page"], row["rule"], row["outcome"], row["by"]) == (
        COMPANY_UID,
        "contact-details",
        "clear",
        "librarian",
    )


@TRANSPORTS
def test_second_compile_asks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    two_notes(root)
    compile_store(root, two_page_model(), monkeypatch, batch=batch)
    before = ledger_rows(root)

    two_notes(root)
    again = two_page_model()
    assert compile_store(root, again, monkeypatch, batch=batch) == 0

    assert again.asked == []
    assert ledger_rows(root) == before
    assert GENERAL_EMAIL in text_of(root, COMPANY_PAGE)
    assert PRIVATE_EMAIL not in text_of(root, PERSON_PAGE)


@TRANSPORTS
def test_a_page_with_no_flagged_value_asks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, "Ada Quill likes letterpress.\n")
    model = two_page_model()
    model.merge = {"# Ada Quill": "Ada likes letterpress."}
    compile_store(root, model, monkeypatch, batch=batch)
    assert model.asked == []
    assert not (root / "wiki" / "_privacy_clears.jsonl").exists()


def test_a_store_with_no_setting_keeps_the_match_off_public_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", UNMAPPED)
    two_notes(root)
    compile_store(root, two_page_model(), monkeypatch)

    holding = files_holding(root, PRIVATE_EMAIL)
    assert len(holding) == 1
    assert next(iter(holding)).startswith("excluded/sensitivity/contact-details/")
    assert "emails" not in parse_frontmatter(text_of(root, PERSON_PAGE))[0]


@pytest.mark.parametrize("config", [MAPPED, UNMAPPED], ids=["mapped", "unmapped"])
def test_the_pointer_resolves_to_the_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    root = seed(tmp_path / "k", config)
    two_notes(root)
    compile_store(root, two_page_model(), monkeypatch)
    with opened(root) as store:
        shown = store.vault.resolve(text_of(root, PERSON_PAGE))
    assert PRIVATE_EMAIL in shown
