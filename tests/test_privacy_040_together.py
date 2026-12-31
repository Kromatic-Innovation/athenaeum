# SPDX-License-Identifier: Apache-2.0
"""What no one of the privacy branches could check on its own (athenaeum#4000,
athenaeum#4001, athenaeum#4003, athenaeum#4490, athenaeum#4511)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.name_mentions import PersonNames
from athenaeum.storage import cards as storage_cards
from athenaeum.storage.withheld import card_from
from tests.test_batch_mode import _open_stores  # noqa: F401  (autouse)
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


def test_a_shortened_name_is_not_another_persons_longer_name() -> None:
    names = PersonNames([("alex", "a"), ("alex (0a1b2c3d)", "b")])

    assert names.standalone("Alex rang on Monday.", "alex", "a")[:2] == (1, 1)
