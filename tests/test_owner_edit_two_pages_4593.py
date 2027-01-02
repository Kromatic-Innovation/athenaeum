# SPDX-License-Identifier: Apache-2.0
"""One note, two pages, an edit on one of them: the next run adds the note's text only where it
is missing (athenaeum#4593 with athenaeum#4562)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests import test_owner_edit_4593 as one_page
from tests.privacy_support import COMPANY_PAGE, PERSON_PAGE, Model, compile_store, note, text_of
from tests.test_batch_mode import _open_stores  # noqa: F401 - its stores end with the test

OWNER, both, cache, root = one_page.OWNER, one_page.both, one_page.cache, one_page.root
ADDED = {COMPANY_PAGE: "It moved to the harbour.", PERSON_PAGE: "She moved."}
TITLES = {COMPANY_PAGE: "# Larkspur Press", PERSON_PAGE: "# Ada Quill"}


class Edited(Model):
    """Both pages are updated; the owner saves *page* while the model works on it."""

    def __init__(self, root: Path, page: str | None) -> None:
        super().__init__({}, merge={TITLES[name]: text for name, text in ADDED.items()})
        self.root, self.page = root, page

    def respond(self, params: dict[str, Any]) -> str:
        text = params["messages"][0]["content"]
        if self.page and "## Existing page content" in text and TITLES[self.page] in text:
            path, self.page = self.root / "wiki" / self.page, None
            path.write_text(path.read_text(encoding="utf-8") + f"\n{OWNER}\n", encoding="utf-8")
        return super().respond(params)


@both
@pytest.mark.parametrize("edited", [COMPANY_PAGE, PERSON_PAGE])
def test_each_page_has_the_text_of_the_note_once(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
    edited: str,
) -> None:
    (other,) = set(ADDED) - {edited}
    note(root, 0, "Larkspur Press moved. Ada Quill moved.\n")
    assert compile_store(root, Edited(root, edited), monkeypatch, batch=batch) == 0
    assert ADDED[edited] not in text_of(root, edited)
    assert len(list((root / "raw").rglob("*.md"))) == 1
    assert compile_store(root, Edited(root, None), monkeypatch, batch=batch) == 0
    assert OWNER in text_of(root, edited)
    for page, text in ADDED.items():
        assert text_of(root, page).count(text) == 1, page
    assert not list((root / "raw").rglob("*.md"))
    assert OWNER not in text_of(root, other)
