# SPDX-License-Identifier: Apache-2.0
"""A compile with ``privacy.labels`` set, against the real model (athenaeum#4490).

The stub layer (``test_label_pairs_eval_stub.py``) shows what code decides. This shows that
it holds when a real model classifies the note: the text of a stricter note reaches no
looser page.

Marker: ``pytest.mark.eval`` — deselected by default (see pyproject).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.librarian import run
from athenaeum.models import parse_frontmatter
from tests.evals.harness import live_ready
from tests.test_batch_mode import _open_stores  # noqa: F401  (autouse)
from tests.test_stricter_note import ORDER, SENTINEL, _cards, _page, _root, _store

pytestmark = pytest.mark.eval


def test_a_stricter_note_reaches_no_looser_page(tmp_path: Path) -> None:
    ready, reason = live_ready()
    if not ready:
        pytest.skip(reason)
    note = (
        "---\nuid: zq000001\ntype: company\nname: Thornhollow\naccess: confidential\n---\n\n"
        f"The board of Thornhollow agreed to buy Harrowgate Looms. The code name of the deal "
        f"is {SENTINEL}.\n"
    )
    root = _root(tmp_path, [note])

    assert run(_store(root)) == 0

    [card] = _cards(root)
    assert SENTINEL in card.value
    assert card.pointer in _page(root, "zq000001")
    for path in (root / "wiki").rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        if SENTINEL not in text:
            continue
        label = parse_frontmatter(text)[0].get("access")
        assert label in ORDER and ORDER.index(label) >= ORDER.index("confidential"), path.name
