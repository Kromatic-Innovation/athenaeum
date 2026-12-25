# SPDX-License-Identifier: Apache-2.0
"""The decision queue lists the wiki a constant number of times (athenaeum#4162)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.decisions import list_pending_decisions
from athenaeum.storage.wiki_dir import DirView
from tests.store_support import open_test_store as store_for


def _knowledge(root: Path, n: int) -> Path:
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    blocks = ["# Pending Questions"]
    for i in range(n):
        (wiki / f"{i:08x}-page-{i}.md").write_text(
            f"---\nuid: '{i:08x}'\nname: Page {i}\n---\nbody\n", encoding="utf-8"
        )
        blocks.append(
            f'## [2026-01-01] Entity: "page-{i}" (from sessions/s{i}.md)\n'
            f"- [ ] Question number {i}?\n**Conflict type**: ambiguous\n"
            f"**Description**: d{i}"
        )
    (wiki / "_pending_questions.md").write_text(
        "\n\n---\n\n".join(blocks) + "\n", encoding="utf-8"
    )
    return root


def _count_wiki_listings(
    monkeypatch: pytest.MonkeyPatch, root: Path, n: int
) -> tuple[int, list[dict]]:
    knowledge = _knowledge(root, n)
    wiki = (knowledge / "wiki").resolve()
    seen: list[int] = []
    real = DirView._listing

    def counting(self: DirView, prefix: str, *args: object, **kwargs: object):
        if Path(self.root).resolve() == wiki and not prefix:
            seen.append(1)
        return real(self, prefix, *args, **kwargs)

    monkeypatch.setattr(DirView, "_listing", counting)
    items = list_pending_decisions(store_for(knowledge))
    monkeypatch.undo()
    return len(seen), items


def test_wiki_listed_a_constant_number_of_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    few, few_items = _count_wiki_listings(monkeypatch, tmp_path / "few", 2)
    many, many_items = _count_wiki_listings(monkeypatch, tmp_path / "many", 25)

    assert (len(few_items), len(many_items)) == (2, 25)
    assert many == few
    # Subjects still resolve from the one listing.
    assert all(i["payload"]["subjects"][0]["title"].startswith("Page ") for i in many_items)
