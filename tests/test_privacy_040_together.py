# SPDX-License-Identifier: Apache-2.0
"""What no one of the privacy branches could check on its own (athenaeum#4000,
athenaeum#4001, athenaeum#4003, athenaeum#4490, athenaeum#4511)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.models import parse_frontmatter
from athenaeum.storage import cards as storage_cards
from athenaeum.storage.hold_net import hold_rows
from athenaeum.storage.withheld import card_from
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    MAPPED,
    compile_store,
    leave_undecided_in_the_text,
    note,
    page,
    seed,
    text_of,
)
from tests.test_batch_mode import _FakeClient, _open_stores  # noqa: F401  (autouse)
from tests.test_privacy_questions import EMAIL as HELD
from tests.test_privacy_questions import TRANSPORTS, answer, merged, questions
from tests.test_stricter_note import (
    BOTH,
    CONFIG,
    SENTINEL,
    _cards,
    _compile,
    _drop,
    _dropped,
    _env,  # noqa: F401  (autouse)
    _note,
    _outside,
    _page,
    _restore,
    _root,
    _store,
)

EMAIL = "ann.reed@thornhollow.example"


@BOTH
def test_a_stricter_note_with_a_held_value_leaves_only_the_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [])
    note = _note("zq000001", "confidential") + f"Write to {EMAIL}.\n"
    path = _drop(root, "sessions/standup.md", note)

    asked = _compile(root, monkeypatch, batch)

    assert not path.exists()
    assert not any("## Existing page content" in one for one in asked)
    (card,) = _cards(root)
    assert EMAIL in card.value and SENTINEL in card.value
    assert card.record_id in _page(root, "zq000001")
    assert EMAIL not in _outside(root)


@pytest.mark.parametrize("copy", ["kept-aside", "card-only"])
def test_a_dropped_stricter_note_with_a_held_value_is_restored_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    root, ref, listed = _dropped(
        tmp_path, monkeypatch, False, "delete", f"Write to {EMAIL}.\n"
    )
    if copy == "card-only":
        monkeypatch.setattr(storage, "find_undo_for_path", lambda *_a, **_k: [])

    assert _restore(root, listed) == 0

    (restored,) = (root / "raw").rglob("*.md")
    assert EMAIL in restored.read_text()


def test_a_card_gains_a_page_over_the_version_that_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, [])
    store = _store(root)
    record_id = "1" * 32

    def keep(page: str) -> None:
        storage_cards.keep_note_card(
            store, CONFIG, location="vault", record_id=record_id, text="text", page=page
        )

    keep("zq000001")
    real = storage_cards.put_record

    def with_another_first(dest: Any, name: str, rendered: str, **kw: Any) -> None:
        monkeypatch.setattr(storage_cards, "put_record", real)
        keep("zq000002")  # another process, between the read and the write
        real(dest, name, rendered, **kw)

    monkeypatch.setattr(storage_cards, "put_record", with_another_first)

    keep("zq000004")

    (path,) = (root / "vault").rglob(f"{record_id}.md")
    card = card_from(path.read_text(), "stricter-note")
    assert card is not None
    assert sorted(card.pages) == ["zq000001", "zq000002", "zq000004"]


LABELLED = {**MAPPED, "privacy": {"labels": CONFIG["privacy"]["labels"]}}


def _company(access: str = "") -> str:
    return page(COMPANY_UID, "company", "Larkspur Press").replace("---\n\n#", f"{access}---\n\n#")


@TRANSPORTS
def test_a_value_put_back_on_a_confidential_page_leaves_its_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    pages = {COMPANY_PAGE: _company("access: confidential\n")}
    root = seed(tmp_path / "k", LABELLED, pages=pages)
    note(root, 0, "---\naccess: confidential\n---\n\nLarkspur Press moved.\n")
    compile_store(root, merged(HELD, "Larkspur Press"), monkeypatch, batch=batch)
    assert HELD not in text_of(root, COMPANY_PAGE)
    (asked,) = questions(root)

    assert answer(root, asked, "not private").applied

    after = text_of(root, COMPANY_PAGE)
    assert HELD in after and parse_frontmatter(after)[0]["access"] == "confidential"


@TRANSPORTS
def test_putting_a_value_back_leaves_the_pointer_to_a_stricter_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", LABELLED, pages={COMPANY_PAGE: _company()})
    note(root, 0, "---\naccess: confidential\n---\n\nLarkspur Press is for sale.\n")
    note(root, 1, "Larkspur Press moved.\n")
    compile_store(root, merged(HELD, "Larkspur Press"), monkeypatch, batch=batch)
    withheld = text_of(root, COMPANY_PAGE)
    pointer = withheld[withheld.index("[sensitive:stricter-note") :].splitlines()[0]
    (asked,) = questions(root)

    assert answer(root, asked, "not private").applied

    after = text_of(root, COMPANY_PAGE)
    assert HELD in after and pointer in after


@TRANSPORTS
def test_a_note_about_somebody_else_leaves_a_shortened_first_name_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED, pages={})
    note(root, 0, page("bbbb0001", "person", "Ada ada@home.example.com", "Joined in May."))
    model = merged("", "Ada")
    compile_store(root, model, monkeypatch, batch=batch)
    (shortened,) = (root / "wiki").glob("bbbb0001*.md")
    before = shortened.read_text()
    assert str(parse_frontmatter(before)[0]["name"]).startswith("Ada (")

    note(root, 1, "Ada Lovelace gave the opening talk.\n")
    compile_store(root, model, monkeypatch, batch=batch)

    assert shortened.read_text() == before


@TRANSPORTS
def test_a_page_not_written_for_a_changed_label_holds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", LABELLED, pages={COMPANY_PAGE: _company()})
    note(root, 0, "Larkspur Press moved.\n")
    leave_undecided_in_the_text(monkeypatch)
    model = merged(HELD, "Larkspur Press")
    real = model.respond

    def labelled_meanwhile(params: dict[str, Any]) -> str:
        reply = real(params)
        if "## Existing page content" in params["messages"][0]["content"]:
            (root / "wiki" / COMPANY_PAGE).write_text(_company("access: confidential\n"))
        return reply

    model.client = _FakeClient(labelled_meanwhile)

    compile_store(root, model, monkeypatch, batch=batch)

    assert text_of(root, COMPANY_PAGE) == _company("access: confidential\n")
    assert list((root / "raw").rglob("*.md"))
    assert not hold_rows()
