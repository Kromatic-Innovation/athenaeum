# SPDX-License-Identifier: Apache-2.0
"""Follow-ups to athenaeum#3539 (issue athenaeum#3644).

M1: the full-echo merge transport relocates trailing prose too.
M2: lazy continuation ends at a new block, and ``insert_after`` on a definition
anchor is separated from it by a blank line.
S3: CLI / CAS coverage for ``repair --board-retellings`` and the mode mutex.
No LLM, no network.
"""

from __future__ import annotations

import argparse
import inspect
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import athenaeum._cmd_repair as cmd_mod
import athenaeum.repair as repair_mod
from athenaeum import batch
from athenaeum._cmd_repair import add_repair_subparser, cmd_repair
from athenaeum.footnote_markers import relocate_trailing_prose
from athenaeum.models import EntityAction
from athenaeum.repair import find_board_retellings, repair_trailing_prose
from athenaeum.storage import ConflictError
from athenaeum.tiers import (
    apply_merge_ops,
    parse_tier3_merge,
    tier3_merge,
    tier3_merge_full,
)

PAGE = (
    "# Acquisition\n\n"
    "## Definition\n\n"
    "The first AARRR stage.[^1]\n\n"
    "[^1]: raw/a.md\n"
    "[^2]: raw/b.md\n"
)
LATE = PAGE + "\nLate merged prose.[^3]\n\n[^3]: raw/z.md\n"
EXPECTED_LATE = (
    "# Acquisition\n\n## Definition\n\nThe first AARRR stage.[^1]\n\n"
    "Late merged prose.[^3]\n\n"
    "[^1]: raw/a.md\n[^2]: raw/b.md\n[^3]: raw/z.md\n"
)


def _action() -> EntityAction:
    return EntityAction(
        kind="update",
        name="Acquisition",
        entity_type="",
        tags=[],
        access="",
        existing_uid="a1b2c3d4",
        observations="A late claim.",
    )


def _resp(text: str) -> MagicMock:
    r = MagicMock()
    r.content = [MagicMock(text=text)]
    r.stop_reason = "end_turn"
    return r


# --- M1: full-echo transport -------------------------------------------------


def test_parse_tier3_merge_relocates_trailing_prose() -> None:
    out, esc = parse_tier3_merge(LATE, _action(), "raw/z.md", PAGE)
    assert esc is None
    assert out is not None and out.rstrip("\n") == EXPECTED_LATE.rstrip("\n")


def test_tier3_merge_full_entry_point_relocates() -> None:
    client = MagicMock()
    client.messages.create.return_value = _resp("ADDS_NEW_CLAIM: true\n" + LATE)
    out, esc = tier3_merge_full(_action(), PAGE, "raw/z.md", client)
    assert esc is None
    assert out is not None and out.rstrip("\n") == EXPECTED_LATE.rstrip("\n")


def test_tier3_merge_sync_fallback_relocates() -> None:
    """The sync path: an unparseable ops reply falls back to the full echo."""
    client = MagicMock()
    client.messages.create.side_effect = [
        _resp("this is not an ops list"),
        _resp("ADDS_NEW_CLAIM: true\n" + LATE),
    ]
    out, esc = tier3_merge(_action(), PAGE, "raw/z.md", client)
    assert esc is None
    assert out is not None and out.rstrip("\n") == EXPECTED_LATE.rstrip("\n")
    assert client.messages.create.call_count == 2


def test_batch_fallback_reaches_the_relocating_choke_point() -> None:
    """batch.py's fallback calls ``tier3_merge_full`` -- the same function the
    sync fallback ends in -- so the guarantee holds there by construction."""
    assert "updated_body, esc = tier3_merge_full(" in inspect.getsource(batch)


# --- M2: lazy continuation ends at a new block -------------------------------


@pytest.mark.parametrize(
    "tail",
    [
        "- New claim.[^3]",
        "* New claim.[^3]",
        "+ New claim.[^3]",
        "1. New claim.[^3]",
        "2) New claim.[^3]",
        "> Quoted claim.[^3]",
        "---",
        "***",
        "___",
        "- - -",
    ],
)
def test_new_block_line_ends_the_definition(tail: str) -> None:
    body = f"Text.[^1]\n\n[^1]: raw/a.md\n{tail}\n"
    out = relocate_trailing_prose(body)
    assert out == f"Text.[^1]\n\n{tail}\n\n[^1]: raw/a.md\n"
    assert relocate_trailing_prose(out) == out


def test_new_block_after_definition_keeps_a_following_definition() -> None:
    body = "Text.[^1]\n\n[^1]: raw/a.md\n- New claim.[^3]\n\n[^3]: raw/c.md\n"
    out = relocate_trailing_prose(body)
    assert out == "Text.[^1]\n\n- New claim.[^3]\n\n[^1]: raw/a.md\n[^3]: raw/c.md\n"


def test_plain_prose_line_is_still_a_lazy_continuation() -> None:
    body = "Text.[^1]\n\n[^1]: first part\nlazy rest of it\n"
    assert relocate_trailing_prose(body) == body


def test_insert_after_definition_with_single_newline_is_hoisted() -> None:
    out = apply_merge_ops(
        PAGE, [{"op": "insert_after", "anchor": "[^2]: raw/b.md", "text": "\nTail prose."}]
    )
    assert out.index("Tail prose.") < out.index("[^1]: raw/a.md")
    assert out.rstrip().endswith("[^2]: raw/b.md")


def test_insert_after_definition_with_list_item_and_new_footnote() -> None:
    out = apply_merge_ops(
        PAGE,
        [
            {
                "op": "insert_after",
                "anchor": "[^2]: raw/b.md",
                "text": "\n- New claim.[^3]\n\n[^3]: raw/c.md",
            }
        ],
    )
    assert out == (
        "# Acquisition\n\n## Definition\n\nThe first AARRR stage.[^1]\n\n"
        "- New claim.[^3]\n\n[^1]: raw/a.md\n[^2]: raw/b.md\n[^3]: raw/c.md\n"
    )


def test_insert_after_definition_without_leading_newline_is_untouched() -> None:
    out = apply_merge_ops(
        PAGE, [{"op": "insert_after", "anchor": "[^2]: raw/b.md", "text": " (extended)"}]
    )
    assert "[^2]: raw/b.md (extended)" in out


def test_repair_trailing_prose_fixes_list_item_and_block_shapes(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    fm = "---\nuid: {u}\nname: P{u}\ntype: concept\n---\n"
    pages = {
        "a1-p.md": fm.format(u="a1") + PAGE + "- New claim.[^3]\n\n[^3]: raw/c.md\n",
        "b2-p.md": fm.format(u="b2") + PAGE + "> Quoted.\n",
        "c3-p.md": fm.format(u="c3") + PAGE + "---\n",
    }
    for name, text in pages.items():
        (wiki / name).write_text(text, encoding="utf-8")
    applied = repair_trailing_prose(wiki, apply=True)
    assert applied.files_changed == 3 and not applied.errors
    a = (wiki / "a1-p.md").read_text(encoding="utf-8")
    assert a.index("- New claim.") < a.index("[^1]: raw/a.md")
    assert a.rstrip().endswith("[^3]: raw/c.md")
    b = (wiki / "b2-p.md").read_text(encoding="utf-8")
    assert b.index("> Quoted.") < b.index("[^1]: raw/a.md")
    c = (wiki / "c3-p.md").read_text(encoding="utf-8")
    assert c.index("---\n\n[^1]") > 0 and c.rstrip().endswith("[^2]: raw/b.md")
    assert repair_trailing_prose(wiki).files_changed == 0


# --- S3: board-retellings CLI, lock, CAS retry, mode mutex -------------------


def _fm(uid: str, extra: str = "") -> str:
    return f"---\nuid: {uid}\nname: P{uid}\ntype: concept\n{extra}---\n"


def _board_page(uid: str, n: int) -> str:
    defs = "\n".join(f"[^{i}]: raw/mural-board-summary/b{i}.md" for i in range(1, n + 1))
    return _fm(uid) + "# T\n\nClaim.[^1]\n\n" + defs + "\n"


def _args(**kw: object) -> argparse.Namespace:
    base: dict[str, object] = dict(
        tag_indent=False,
        value_quoting=False,
        legacy_source_slugs=False,
        backfill_sources=False,
        bounce_fold=False,
        contact_records=False,
        fold_targets=False,
        all=False,
        apply=False,
        retire_pageless=False,
        trailing_prose=False,
        board_retellings=False,
        min_board_sources=10,
        board_marker="mural-board-summary/",
        flag_recompile=False,
        wiki_root=None,
        knowledge_root=None,
        projects_root=None,
        contacts_root=None,
        limit=None,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def _wiki(tmp_path: Path, pages: dict[str, str]) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for name, text in pages.items():
        (wiki / name).write_text(text, encoding="utf-8")
    return wiki


def test_cli_board_retellings_found_suspects_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wiki = _wiki(tmp_path, {"a-big.md": _board_page("a", 12)})
    assert cmd_repair(_args(board_retellings=True, wiki_root=wiki)) == 2
    out = capsys.readouterr().out
    assert "board-retellings" in out and "a-big.md" in out
    assert cmd_repair(_args(board_retellings=True, wiki_root=wiki, min_board_sources=50)) == 0


@pytest.mark.parametrize("mode", ["trailing_prose", "board_retellings"])
def test_cli_apply_takes_the_run_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    calls: list[Path] = []
    real = cmd_mod._acquire_or_exit

    def spy(root: Path, args: argparse.Namespace, cfg: object) -> object:
        calls.append(root)
        return real(root, args, cfg)

    monkeypatch.setattr(cmd_mod, "_acquire_or_exit", spy)
    wiki = _wiki(tmp_path, {"a-big.md": _board_page("a", 12) + "\nLate.\n"})
    kw: dict[str, object] = {mode: True, "wiki_root": wiki, "apply": True}
    if mode == "board_retellings":
        kw["flag_recompile"] = True
    cmd_repair(_args(**kw))
    assert calls == [wiki.parent]


def test_cli_apply_flags_page_for_recompile(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path, {"a-big.md": _board_page("a", 12)})
    cmd_repair(_args(board_retellings=True, wiki_root=wiki, apply=True, flag_recompile=True))
    assert "needs_split: true" in (wiki / "a-big.md").read_text(encoding="utf-8")


def test_find_board_retellings_retries_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _wiki(tmp_path, {"a-big.md": _board_page("a", 12)})
    real = repair_mod._atomic_write
    attempts: list[int] = []

    def flaky(path: Path, text: str, *, expect: object) -> object:
        attempts.append(1)
        if len(attempts) == 1:
            raise ConflictError("raced")
        return real(path, text, expect=expect)

    monkeypatch.setattr(repair_mod, "_atomic_write", flaky)
    report = find_board_retellings(wiki, flag_for_recompile=True, apply=True)
    assert len(attempts) == 2
    assert report.flagged == 1 and not report.errors
    assert len(report.pages) == 1  # listed once, not once per attempt
    assert "needs_split: true" in (wiki / "a-big.md").read_text(encoding="utf-8")


def test_find_board_retellings_conflict_exhausts_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _wiki(tmp_path, {"a-big.md": _board_page("a", 12)})

    def always(path: Path, text: str, *, expect: object) -> object:
        raise ConflictError("raced")

    monkeypatch.setattr(repair_mod, "_atomic_write", always)
    report = find_board_retellings(wiki, flag_for_recompile=True, apply=True)
    assert report.flagged == 0
    assert len(report.errors) == 1 and "write_error" in report.errors[0][1]


def test_find_board_retellings_drops_page_that_stops_qualifying_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _wiki(tmp_path, {"a-big.md": _board_page("a", 12)})
    page = wiki / "a-big.md"

    def shrink(path: Path, text: str, *, expect: object) -> object:
        page.write_text(_board_page("a", 2), encoding="utf-8")  # a concurrent edit
        raise ConflictError("raced")

    monkeypatch.setattr(repair_mod, "_atomic_write", shrink)
    report = find_board_retellings(wiki, flag_for_recompile=True, apply=True)
    assert report.pages == [] and report.flagged == 0 and not report.errors


def test_repair_mode_flags_are_a_mutex_group() -> None:
    parser = argparse.ArgumentParser()
    add_repair_subparser(parser.add_subparsers(dest="command"))
    ok = parser.parse_args(["repair", "--board-retellings"])
    assert ok.board_retellings is True and ok.trailing_prose is False
    ok = parser.parse_args(["repair", "--trailing-prose"])
    assert ok.trailing_prose is True
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["repair", "--trailing-prose", "--board-retellings"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["repair"])  # a mode is required
    assert exc.value.code == 2
