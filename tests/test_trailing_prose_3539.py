# SPDX-License-Identifier: Apache-2.0
"""Prose never sits after the footnote block (issue athenaeum#3539)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from athenaeum._cmd_repair import cmd_repair
from athenaeum.footnote_markers import relocate_trailing_prose
from athenaeum.repair import find_board_retellings, repair_trailing_prose
from athenaeum.tiers import (
    _append_source_citation,
    apply_merge_ops,
    parse_tier3_merge_append,
)


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


PAGE = (
    "# Acquisition\n\n"
    "## Definition\n\n"
    "The first AARRR stage.[^1]\n\n"
    "[^1]: raw/a.md\n"
    "[^2]: raw/b.md\n"
)


def test_clean_page_is_returned_unchanged() -> None:
    assert relocate_trailing_prose(PAGE) is PAGE


def test_no_footnotes_is_unchanged() -> None:
    body = "# T\n\nJust prose.\n"
    assert relocate_trailing_prose(body) == body


def test_trailing_prose_moves_above_definitions_in_order() -> None:
    body = PAGE + "\n## Workshop\n\nBoard one text.[^3]\n\nBoard two text.\n\n[^3]: raw/c.md\n"
    out = relocate_trailing_prose(body)
    assert out == (
        "# Acquisition\n\n## Definition\n\nThe first AARRR stage.[^1]\n\n"
        "## Workshop\n\nBoard one text.[^3]\n\nBoard two text.\n\n"
        "[^1]: raw/a.md\n[^2]: raw/b.md\n[^3]: raw/c.md\n"
    )
    assert relocate_trailing_prose(out) == out  # idempotent


def test_continuation_lines_stay_with_their_definition() -> None:
    body = "Text.[^1]\n\n[^1]: raw/a.md\n    second line\n\nLate prose.\n"
    out = relocate_trailing_prose(body)
    assert out == "Text.[^1]\n\nLate prose.\n\n[^1]: raw/a.md\n    second line\n"


def test_definition_inside_code_fence_is_not_a_definition() -> None:
    body = "Intro.\n\n```\n[^9]: not a def\n```\n\nMore.\n\n[^1]: raw/a.md\n"
    assert relocate_trailing_prose(body) == body


def test_append_section_lands_above_footnote_block() -> None:
    text = "New claim.[^3]\n\n[^3]: raw/c.md"
    out = apply_merge_ops(PAGE, [{"op": "append_section", "text": text}])
    idx_prose = out.index("New claim.")
    assert idx_prose < out.index("[^1]: raw/a.md")
    assert out.rstrip().endswith("[^3]: raw/c.md")
    assert out.index("[^3]: raw/c.md") > out.index("[^2]: raw/b.md")


def test_prose_only_append_section_lands_above() -> None:
    out = apply_merge_ops(PAGE, [{"op": "append_section", "text": "## Notes\n\nA note."}])
    assert out.index("## Notes") < out.index("[^1]: raw/a.md")
    assert out.rstrip().endswith("[^2]: raw/b.md")


def test_insert_after_last_definition_is_hoisted() -> None:
    out = apply_merge_ops(
        PAGE, [{"op": "insert_after", "anchor": "[^2]: raw/b.md", "text": "\n\nTail prose."}]
    )
    assert out.index("Tail prose.") < out.index("[^1]: raw/a.md")


def test_append_mode_delta_lands_above_footnote_block() -> None:
    class _A:
        name = "Acquisition"
        from_person_hint = False
        existing_uid = ""
        observations = ""

    merged, esc = parse_tier3_merge_append(
        "ADDS_NEW_CLAIM: true\nA new claim.[^1]\n\n[^1]: raw/z.md",
        _A(),  # type: ignore[arg-type]
        "raw/z.md",
        PAGE,
    )
    assert esc is None and merged is not None
    assert merged.index("A new claim.") < merged.index("[^1]: raw/a.md")


def test_citation_only_path_stays_a_clean_tail() -> None:
    out = _append_source_citation(PAGE, "raw/q.md")
    assert relocate_trailing_prose(out) == out


# --- repair ---------------------------------------------------------------


def _wiki(tmp_path: Path, pages: dict[str, str]) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for name, text in pages.items():
        (wiki / name).write_text(text, encoding="utf-8")
    return wiki


def _fm(uid: str, extra: str = "") -> str:
    return f"---\nuid: {uid}\nname: P{uid}\ntype: concept\n{extra}---\n"


def test_repair_trailing_prose_dry_run_then_apply(tmp_path: Path) -> None:
    bad = _fm("a1") + PAGE + "\nLate prose.\n"
    good = _fm("b2") + PAGE
    tomb = _fm("c3", "status: folded\nfolded_into: x\n") + PAGE + "\nLate prose.\n"
    wiki = _wiki(tmp_path, {"a1-p.md": bad, "b2-p.md": good, "c3-p.md": tomb})

    dry = repair_trailing_prose(_wiki_store(wiki))
    assert dry.files_changed == 1
    assert (wiki / "a1-p.md").read_text(encoding="utf-8") == bad  # dry run writes nothing

    applied = repair_trailing_prose(_wiki_store(wiki), apply=True)
    assert applied.files_changed == 1 and not applied.errors
    fixed = (wiki / "a1-p.md").read_text(encoding="utf-8")
    assert fixed.startswith(_fm("a1"))
    assert fixed.index("Late prose.") < fixed.index("[^1]: raw/a.md")
    assert (wiki / "b2-p.md").read_text(encoding="utf-8") == good
    assert repair_trailing_prose(_wiki_store(wiki)).files_changed == 0  # idempotent


def _board_page(uid: str, n: int, extra: str = "") -> str:
    defs = "\n".join(f"[^{i}]: raw/mural-board-summary/b{i}.md" for i in range(1, n + 1))
    return _fm(uid, extra) + "# T\n\nClaim.[^1]\n\n" + defs + "\n"


def test_board_retellings_lists_and_flags(tmp_path: Path) -> None:
    wiki = _wiki(
        tmp_path,
        {
            "a-big.md": _board_page("a", 12),
            "b-small.md": _board_page("b", 3),
            "c-big.md": _board_page("c", 15, "needs_split: true\n"),
            "d-tomb.md": _board_page("d", 20, "status: folded\nfolded_into: x\n"),
        },
    )
    listed = find_board_retellings(_wiki_store(wiki), min_sources=10)
    assert [p[0].name for p in listed.pages] == ["c-big.md", "a-big.md"]
    assert listed.already_flagged == 1

    lower = find_board_retellings(_wiki_store(wiki), min_sources=2)
    assert len(lower.pages) == 3

    dry = find_board_retellings(_wiki_store(wiki), flag_for_recompile=True)
    assert dry.flagged == 1
    assert "needs_split" not in (wiki / "a-big.md").read_text(encoding="utf-8")

    done = find_board_retellings(_wiki_store(wiki), flag_for_recompile=True, apply=True)
    assert done.flagged == 1 and not done.errors
    assert "needs_split: true" in (wiki / "a-big.md").read_text(encoding="utf-8")
    assert (wiki / "b-small.md").read_text(encoding="utf-8") == _board_page("b", 3)

    custom = find_board_retellings(_wiki_store(wiki), min_sources=1, marker="no-such-marker/")
    assert custom.pages == []


def _args(**kw: object) -> argparse.Namespace:
    base: dict[str, object] = dict(
        tag_indent=False, value_quoting=False, legacy_source_slugs=False,
        backfill_sources=False, bounce_fold=False, contact_records=False,
        fold_targets=False, all=False, apply=False, retire_pageless=False,
        trailing_prose=False, board_retellings=False, min_board_sources=10,
        board_marker="mural-board-summary/", flag_recompile=False,
        wiki_root=None, knowledge_root=None, projects_root=None,
        contacts_root=None, limit=None,
    )
    base.update(kw)
    if base.get("wiki_root") is not None and base.get("knowledge_root") is None:
        # One store owns one wiki: --wiki-root needs its --knowledge-root (athenaeum#3646).
        base["knowledge_root"] = Path(str(base["wiki_root"])).parent
    return argparse.Namespace(**base)


def test_cli_trailing_prose_dry_run_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wiki = _wiki(tmp_path, {"a1-p.md": _fm("a1") + PAGE + "\nLate prose.\n"})
    assert cmd_repair(_args(trailing_prose=True, wiki_root=wiki)) == 2
    assert "trailing-prose" in capsys.readouterr().out
    assert cmd_repair(_args(board_retellings=True, wiki_root=wiki)) == 0


def test_multi_paragraph_definition_stays_together() -> None:
    body = "Text.[^1]\n\n[^1]: raw/a.md\n\n    second paragraph\n\nLate prose.\n"
    out = relocate_trailing_prose(body)
    assert out == "Text.[^1]\n\nLate prose.\n\n[^1]: raw/a.md\n\n    second paragraph\n"
    assert relocate_trailing_prose(out) == out


def test_indented_closing_fence_is_recognised() -> None:
    body = "Intro.\n\n ```\n[^9]: sample\n ```\n\nMore.\n\n[^1]: raw/a.md\n"
    assert relocate_trailing_prose(body) == body
    late = body + "\nLate.\n"
    assert relocate_trailing_prose(late).index("Late.") < relocate_trailing_prose(late).index(
        "[^1]: raw/a.md"
    )


def test_lazy_continuation_line_stays_with_its_definition() -> None:
    body = "Text.[^1]\n\n[^1]: first part\nlazy rest of it\n\nLate prose.\n"
    out = relocate_trailing_prose(body)
    assert out == "Text.[^1]\n\nLate prose.\n\n[^1]: first part\nlazy rest of it\n"
    assert relocate_trailing_prose(out) == out
