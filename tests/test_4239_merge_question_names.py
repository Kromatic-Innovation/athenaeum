# SPDX-License-Identifier: Apache-2.0
"""A merge question tells its pages apart, or is not offered (athenaeum#4239)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.decision_digest import queue_digest
from athenaeum.decisions import list_pending_decisions, merge_to_decision, source_info
from athenaeum.pending_merges import PendingMerge, parse_pending_merges, render_block
from athenaeum.storage import facade_for, load_config, roots_more_private_than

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


def _block(sources: list[str]) -> str:
    return render_block(
        merge_target_name="auth",
        sources=sources,
        rationale="r",
        draft_merged_body="d",
        confidence=0.9,
        created_at="2026-01-01",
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
    assert item["not_offered"] == "its pages are named only by identifiers and have no text"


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


@pytest.mark.parametrize(
    "words", ["", "Same first line."], ids=["no-text", "same-first-line"]
)
def test_ordinary_duplicates_are_offered(words: str, tmp_path: Path) -> None:
    a = _page(tmp_path / f"{HEX_A}-acme-corp.md", "Acme Corp", words)
    b = _page(tmp_path / f"{HEX_B}-acme-corp.md", "Acme Corp", words)

    item = merge_to_decision(_merge([a, b]))

    assert "not_offered" not in item
    assert a in item["summary"] and b in item["summary"]


def test_pages_titled_with_digits_are_not_identifiers(tmp_path: Path) -> None:
    a = _page(tmp_path / "20260101.md", "20260101")
    b = _page(tmp_path / "20260102.md", "20260102")

    item = merge_to_decision(_merge([a, b]))

    assert "not_offered" not in item and a not in item["summary"]


def test_whether_to_offer_is_judged_on_every_source_not_the_shown_ones(
    tmp_path: Path,
) -> None:
    a = _page(tmp_path / f"{HEX_A}.md", HEX_A)
    b = _page(tmp_path / f"{HEX_B}.md", "Token rotation", "Refresh tokens.")

    item = merge_to_decision(_merge([a, b]), max_sources=1)

    assert "not_offered" not in item


def test_an_item_not_offered_is_named_in_the_digest_count_and_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "knowledge"
    a = _page(root / "wiki" / f"{HEX_A}.md", HEX_A)
    b = _page(root / "wiki" / f"{HEX_B}.md", HEX_B)
    (root / "wiki" / "_pending_merges.md").write_text(
        "# Pending Merges\n\n" + _block([a, b]), encoding="utf-8"
    )

    digest = queue_digest(facade_for(root, {}))
    assert digest["not_offered_total"] == 1
    assert digest["headline"] == (
        "No decisions need you; 1 not offered (see `decisions list`)"
    )
    main(["decisions", "count", "--path", str(root)])
    assert capsys.readouterr().out.startswith("1 decision pending (0 questions, 1 merge")
    main(["decisions", "list", "--path", str(root)])
    assert "not offered: its pages are named only by identifiers" in capsys.readouterr().out


@pytest.mark.parametrize("private", [True, False], ids=["private", "shared"])
def test_a_page_found_on_a_more_private_surface_shows_its_path_alone(
    private: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "knowledge"
    other = tmp_path / "vault"
    (root / "wiki").mkdir(parents=True)
    a = _page(root / "wiki" / "auth.md", "Auth design", "Public auth.")
    b = _page(other / "secret.md", "Secret plan", "Do not show this.")
    (root / "athenaeum.yaml").write_text(
        "storage:\n  adapters:\n    vault:\n      backing_store: markdown\n"
        f"      surface_root: {other}\n"
        f"      corpus_policy:\n        recallable: {'false' if private else 'true'}\n",
        encoding="utf-8",
    )
    (root / "wiki" / "_pending_merges.md").write_text(
        "# Pending Merges\n\n" + _block([a, b]), encoding="utf-8"
    )

    main(["decisions", "list", "--json", "--path", str(root)])
    (item,) = json.loads(capsys.readouterr().out)

    shown = json.dumps(item)
    assert ("Do not show this." in shown) is not private
    assert ("Secret plan" in shown) is not private
    assert b in shown


def test_a_question_that_refers_to_a_merge_follows_the_merge_rule(
    tmp_path: Path,
) -> None:
    root = tmp_path / "knowledge"
    other = tmp_path / "vault"
    (root / "wiki").mkdir(parents=True)
    a = _page(root / "wiki" / "auth.md", "Auth design", "Public auth.")
    b = _page(other / "secret.md", "Secret plan", "Do not show this.")
    (root / "athenaeum.yaml").write_text(
        "storage:\n  adapters:\n    vault:\n      backing_store: markdown\n"
        f"      surface_root: {other}\n"
        "      corpus_policy:\n        recallable: false\n",
        encoding="utf-8",
    )
    merges = root / "wiki" / "_pending_merges.md"
    merges.write_text("# Pending Merges\n\n" + _block([a, b]), encoding="utf-8")
    (merge,) = parse_pending_merges(merges)
    (root / "wiki" / "_pending_questions.md").write_text(
        "# Pending Questions\n\n"
        '## [2026-01-02] Entity: "auth" (from sessions/x.md)\n'
        "- [ ] Widen it?\n\n**Conflict type**: principled\n"
        f"**Description**: A wider page was folded (proposal {merge.id}).\n",
        encoding="utf-8",
    )

    items = list_pending_decisions(facade_for(root, load_config(root)))
    (question,) = [i for i in items if i["type"] == "question"]

    shown = json.dumps(question)
    assert b in shown and "Secret plan" not in shown


def test_a_sensitive_surfaces_own_queue_shows_its_own_pages(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    other = tmp_path / "vault"
    (root / "wiki").mkdir(parents=True)
    other.mkdir()
    (root / "athenaeum.yaml").write_text(
        "storage:\n  adapters:\n    vault:\n      backing_store: markdown\n"
        "      sensitive: true\n      corpus_policy:\n        embedded: false\n"
        "        recallable: false\n        merge_eligible: false\n"
        f"      surface_root: {other}\n",
        encoding="utf-8",
    )
    store = facade_for(root, load_config(root))

    assert other.resolve() in roots_more_private_than(store)
    assert other.resolve() not in roots_more_private_than(store, location="vault")


def test_next_passes_over_an_item_not_offered_while_another_is_open(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "knowledge"
    hidden = [_page(root / "wiki" / f"{h}.md", h) for h in (HEX_A, HEX_B)]
    named = [
        _page(root / "wiki" / "one.md", "Auth design", "Public auth."),
        _page(root / "wiki" / "two.md", "Auth design", "Refresh tokens."),
    ]
    older = _block(hidden).replace("auth", HEX_A)
    queue = root / "wiki" / "_pending_merges.md"
    queue.write_text(
        "# Pending Merges\n\n" + older + "\n\n---\n\n" + _block(named), encoding="utf-8"
    )

    main(["decisions", "next", "--json", "--path", str(root)])

    assert "not_offered" not in json.loads(capsys.readouterr().out)

    queue.write_text("# Pending Merges\n\n" + older, encoding="utf-8")
    main(["decisions", "next", "--json", "--path", str(root)])
    assert json.loads(capsys.readouterr().out) == {"id": None, "type": None, "not_offered": 1}
    main(["decisions", "next", "--path", str(root)])
    assert capsys.readouterr().out == (
        "No decision to offer: 1 pending, not offered (see `decisions list`).\n"
    )


def test_an_unopened_source_says_so_and_stays_marked_private(tmp_path: Path) -> None:
    page = _page(tmp_path / "secret.md", "Secret plan", "Do not show this.")

    info = source_info(page, may_read=lambda s: False, hidden=lambda p: True)

    assert info["private"] is True
    assert info["problem"] == "not opened: it is not one of the store's own files"
    assert info["gist"] == "" and info["title"] != "Secret plan"
