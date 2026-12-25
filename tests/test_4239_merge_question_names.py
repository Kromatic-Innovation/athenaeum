# SPDX-License-Identifier: Apache-2.0
"""A merge question tells its pages apart, or is not offered (athenaeum#4239)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from athenaeum.decision_digest import queue_digest
from athenaeum.decisions import list_pending_decisions, merge_to_decision
from athenaeum.pending_merges import PendingMerge

HEX_A = "0a1b2c3d4e5f6071"
HEX_B = "9f8e7d6c5b4a3021"


def _page(path: Path, name: str, body: str = "") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ntype: concept\n---\n{body}\n", encoding="utf-8")
    return str(path)


def _merge(sources: list[str], target: str = "auth", display: str = "") -> PendingMerge:
    return PendingMerge(
        id="m1",
        merge_target_name=target,
        display_name=display,
        sources=sources,
        created_at="2026-01-01",
        confidence=0.9,
        rationale="r",
        draft_merged_body="d",
        resolved=False,
        decision="",
        raw_block="",
    )


def test_a_clear_question_is_unchanged(tmp_path: Path) -> None:
    a = _page(tmp_path / "a.md", "Auth design", "Public auth.")
    b = _page(tmp_path / "b.md", "Token rotation", "Refresh tokens.")

    item = merge_to_decision(_merge([a, b]))

    assert item["summary"] == (
        'Merge these 2 pages into "auth"? — "Auth design": Public auth.; '
        '"Token rotation": Refresh tokens.'
    )
    assert "not_offered" not in item
    assert [sorted(s) for s in item["payload"]["sources"]] == [["gist", "path", "title"]] * 2


def test_sources_that_share_a_title_are_told_apart_by_path(tmp_path: Path) -> None:
    a = _page(tmp_path / "auth-a.md", "Auth")
    b = _page(tmp_path / "auth-b.md", "Auth")

    item = merge_to_decision(_merge([a, b]))

    assert f'"Auth" ({a})' in item["summary"]
    assert f'"Auth" ({b})' in item["summary"]
    assert "not_offered" not in item


def test_identifier_names_show_their_paths_and_are_not_offered(tmp_path: Path) -> None:
    a = _page(tmp_path / f"{HEX_A}.md", HEX_A)
    b = _page(tmp_path / f"{HEX_B}.md", HEX_B)

    item = merge_to_decision(_merge([a, b], target=HEX_A))

    assert item["summary"].startswith("Merge these 2 pages into one page? — ")
    assert f'"{HEX_A}" ({a})' in item["summary"]
    assert f'"{HEX_B}" ({b})' in item["summary"]
    assert item["not_offered"] == "its pages cannot be told apart"


def test_identifier_names_with_different_words_are_offered(tmp_path: Path) -> None:
    a = _page(tmp_path / f"{HEX_A}.md", HEX_A, "Public auth.")
    b = _page(tmp_path / f"{HEX_B}.md", HEX_B, "Refresh tokens.")

    assert "not_offered" not in merge_to_decision(_merge([a, b]))


def test_a_display_name_is_still_printed(tmp_path: Path) -> None:
    a = _page(tmp_path / "a.md", "Auth design")

    item = merge_to_decision(_merge([a], target=HEX_A, display=HEX_A))

    assert f'into "{HEX_A}"?' in item["summary"]


def test_a_missing_source_is_said(tmp_path: Path) -> None:
    a = _page(tmp_path / "a.md", "Auth design", "Public auth.")
    gone = str(tmp_path / "gone.md")

    item = merge_to_decision(_merge([a, gone]))

    assert f'"gone" ({gone}) [file not found]' in item["summary"]
    assert "not_offered" not in item


def test_an_unreadable_source_is_said(tmp_path: Path) -> None:
    a = _page(tmp_path / "a.md", "Auth design", "Public auth.")
    bad = tmp_path / "bad.md"
    bad.write_bytes(b"\xff\xfe\x00")

    item = merge_to_decision(_merge([a, str(bad)]))

    assert f'"bad" ({bad}) [file could not be read]' in item["summary"]


def test_when_every_source_is_missing_it_is_not_offered(tmp_path: Path) -> None:
    item = merge_to_decision(_merge([str(tmp_path / "x.md"), str(tmp_path / "y.md")]))

    assert item["not_offered"] == "none of its source files can be read"


def test_a_long_hex_looking_word_is_not_an_identifier(tmp_path: Path) -> None:
    a = _page(tmp_path / "a.md", "defacedfacade")

    assert '— "defacedfacade"' in merge_to_decision(_merge([a]))["summary"]


def _queue(store: Any, blocks: list[tuple[str, list[str]]]) -> None:
    wiki = store.directory("wiki")
    wiki.mkdir(parents=True, exist_ok=True)
    text = "# Pending Merges\n\n"
    for target, sources in blocks:
        listed = "".join(f"- {s}\n" for s in sources)
        text += (
            f'## [2026-01-01] Merge: "{target}"\n'
            f"- [ ] Approve this merge? Sources: {target}\n"
            "**Rationale**: r\n"
            f"**Sources**:\n{listed}"
            "**Confidence**: 0.90\n"
            "**Draft**:\n```markdown\nd\n```\n\n"
        )
    (wiki / "_pending_merges.md").write_text(text, encoding="utf-8")


def test_the_digest_lists_but_does_not_offer_an_untellable_question(store: Any) -> None:
    wiki = store.directory("wiki")
    hex_a = _page(wiki / f"{HEX_A}.md", HEX_A)
    hex_b = _page(wiki / f"{HEX_B}.md", HEX_B)
    named_a = _page(wiki / "a.md", "Auth design", "Public auth.")
    named_b = _page(wiki / "b.md", "Token rotation", "Refresh tokens.")
    _queue(store, [(HEX_A, [hex_a, hex_b]), ("auth", [named_a, named_b])])

    listed = list_pending_decisions(store)
    digest = queue_digest(store)

    assert len(listed) == 2
    assert digest["pending_total"] == 2
    assert ['into "auth"' in i["summary"] for i in digest["actionable_now"]] == [True]


def test_a_relative_source_in_the_wiki_is_not_called_missing(store: Any) -> None:
    wiki = store.directory("wiki")
    _page(wiki / "a.md", "Auth design", "Public auth.")
    _page(wiki / "b.md", "Token rotation", "Refresh tokens.")
    _queue(store, [("auth", ["a.md", "b.md"])])

    [item] = list_pending_decisions(store)

    assert "file not found" not in item["summary"]
    assert '"Auth design": Public auth.' in item["summary"]
