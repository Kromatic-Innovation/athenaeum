# SPDX-License-Identifier: Apache-2.0
"""An ``ingest-answers`` pass with nothing to write is quick (athenaeum#4164)."""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum import _cmd_pending, answers, comparator_answers, corrections
from athenaeum.cli import main
from athenaeum.pii_attribution import QUESTION_CLASSES
from tests.test_ingest_answers_pass_4184 import (
    _block,
    _fold_block,
    _page,
    _pending,
    _seed,
)

#: Generous for a loaded CI machine; the pass takes about a second locally.
_BOUND_SECONDS = 60.0
_GROWTH_FACTOR = 2.0


def _config(root: Path) -> None:
    (root / "athenaeum.yaml").write_text(
        "librarian:\n  corrections:\n    fields:\n"
        "      current_title: {shape: scalar, writers: [svc]}\n",
        encoding="utf-8",
    )


def _question(n: int, ref: str, *, conflict: str = "principled", answer: str = "") -> str:
    mark = "x" if answer else " "
    block = (
        f'## [2026-04-20] Entity: "Entity {n}" (from {ref})\n'
        f"- [{mark}] Which is right {n}?\n"
        f"**Conflict type**: {conflict}\n"
        f"**Description**: Conflicting info {n}.\n"
    )
    return block + (f"\n{answer}\n" if answer else "")


def _blocks() -> list[str]:
    """1,000 blocks: 250 answered and held, none newly answerable."""
    held: list[str] = []
    for n in range(100):
        # Naming a page keeps it held; without one a lost note is closed (athenaeum#4242).
        block = _question(n, f"notes/missing-{n}.md", answer="the second is right")
        named = f"**Compiled page**: notes/missing-{n}.md\n**Conflict type**"
        held.append(block.replace("**Conflict type**", named, 1))
    for n in range(50):
        held.append(_block(n, {"uid": f"dead{n}"}))
    # athenaeum#4242: an unknown answer is asked once more before it is held, and
    # a fold with a page gone is closed: these have been asked, and name two pages.
    mark = "**Superseded answer**: x -- not applied: not one of the accepted words\n"
    for n in range(100):
        pair = f"p{n}-person-{n}+p{n + 100}-person-{n + 100}"
        conflict = "duplicate" if n < 50 else "principled"
        block = _question(n, f"comparator:{pair}", conflict=conflict, answer="maybe")
        held.append(block.replace("**Conflict type**", mark + "**Conflict type**", 1))
    open_blocks = [_question(n, f"notes/open-{n}.md") for n in range(250, 1000)]
    return held + open_blocks


def _store(root: Path, *, raw_files: int) -> Path:
    wiki = _seed(root, pages=200)
    _config(root)
    for n in range(50):
        (wiki / f"dead{n}-old-{n}.md").write_text(
            _page(f"dead{n}", f"Old Number{n}", f"status: folded\nfolded_into: nowhere{n}\n"),
            encoding="utf-8",
        )
    for n in range(raw_files):
        folder = root / "raw" / "auto-memory" / f"s{n // 100}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"m{n}.md").write_text("a note\n", encoding="utf-8")
    _pending(wiki, _blocks())
    return wiki


def _ingest(root: Path, *args: str) -> None:
    assert main(["ingest-answers", "--path", str(root), "--quiet", *args]) == 0


def _best_of_three(root: Path) -> float:
    times = []
    for _ in range(3):
        start = time.perf_counter()
        _ingest(root)
        times.append(time.perf_counter() - start)
    return min(times)


def test_a_pass_with_nothing_new_finishes_within_bound_whatever_the_raw_tree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    small, large = tmp_path / "small", tmp_path / "large"
    _store(small, raw_files=300)
    _store(large, raw_files=3000)
    for root in (small, large):
        _ingest(root)  # the first pass stamps the holds
        capsys.readouterr()
    pending = (small / "wiki" / "_pending_questions.md").read_bytes()
    assert pending.count(b"**Write-back**: held") == 250

    base = _best_of_three(small)
    grown = _best_of_three(large)

    assert (small / "wiki" / "_pending_questions.md").read_bytes() == pending
    assert base < _BOUND_SECONDS
    assert grown < base * _GROWTH_FACTOR + 0.5


def test_held_questions_share_one_wiki_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _seed(tmp_path, pages=80)
    _pending(
        wiki,
        [_fold_block(n, f"gone-{n}+also-{n}") for n in range(5)]
        + [
            _question(n, f"comparator:p{n}-person-{n}+p{n + 9}-person-{n + 9}", answer="maybe")
            for n in range(5)
        ],
    )
    listed: list[bool] = []
    real = _cmd_pending._page_names_by_id

    def counted(view: Any) -> Any:
        listed.append(True)
        return real(view)

    monkeypatch.setattr(_cmd_pending, "_page_names_by_id", counted)

    _ingest(tmp_path)

    assert len(listed) == 1
    assert comparator_answers._find_sides(wiki / "_pending_questions.md", ["p1-person-1"])


def test_corrections_to_folded_pages_share_one_wiki_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _seed(tmp_path, pages=4)
    _config(tmp_path)
    for n in range(6):
        (wiki / f"dead{n}-old-{n}.md").write_text(
            _page(f"dead{n}", f"Old Number{n}", f"status: folded\nfolded_into: nowhere{n}\n"),
            encoding="utf-8",
        )
    _pending(wiki, [_block(n, {"uid": f"dead{n}"}) for n in range(6)])
    built: list[bool] = []
    real = corrections._PointerMaps

    def counted(**kwargs: Any) -> Any:
        built.append(True)
        return real(**kwargs)

    monkeypatch.setattr(corrections, "_PointerMaps", counted)

    _ingest(tmp_path)

    assert len(built) == 1
    text = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
    held = [ln for ln in text.splitlines() if ln.startswith("**Write-back**: held")]
    assert len(held) == 6, held
    assert all("nowhere" in ln for ln in held), held


def test_question_classes_are_evaluated_once_however_often_the_context_is_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    wiki = _seed(tmp_path, pages=4)
    (tmp_path / "athenaeum.yaml").write_text(
        "librarian:\n  corrections:\n    fields:\n"
        "      aliases: {shape: list, writers: [svc]}\n",
        encoding="utf-8",
    )
    # Each write adds an alias, so every following block rebuilds the context.
    _pending(
        wiki,
        [
            _block(n, {"uid": f"p{n}"}, field="aliases", op="add", value=f"Also {n}")
            for n in range(3)
        ],
    )
    builds: list[bool] = []
    real = answers._CorrectionPass.context

    def counted(self: Any) -> Any:
        if self._context is None:
            builds.append(True)
        return real(self)

    monkeypatch.setattr(answers._CorrectionPass, "context", counted)

    with caplog.at_level(logging.WARNING, logger="athenaeum.pii_attribution"):
        assert main(["ingest-answers", "--path", str(tmp_path)]) == 0

    assert len(builds) == 3
    warned = [r for r in caplog.records if "auto mode observing" in r.getMessage()]
    assert len(warned) == len(QUESTION_CLASSES)


@pytest.mark.parametrize(
    "malformed",
    ["## not a header\n- [x] junk\n", '## [2026-04-20] Entity: "E" (from a.md)\njust text\n'],
    ids=["bad_header", "no_checkbox"],
)
def test_a_malformed_block_is_reported_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    malformed: str,
) -> None:
    monkeypatch.setattr(answers, "_MALFORMED_BLOCK_WARNED", set())
    wiki = _seed(tmp_path, pages=2)
    _pending(wiki, [malformed + "\nfield-correction\n", _block(1, {"uid": "p1"})])

    with caplog.at_level(logging.WARNING):
        assert main(["ingest-answers", "--path", str(tmp_path)]) == 0

    logged = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    reports = capsys.readouterr().err.splitlines() + logged
    about = [
        line
        for line in reports
        if "malformed header" in line
        or "without `- [ ]`" in line
        or "without checkbox" in line
        or "Preserving malformed" in line
    ]
    assert len(about) == 1, about


def test_log_lines_carry_timestamps_and_the_summary_reports_elapsed_seconds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _seed(tmp_path, pages=2)
    _pending(wiki, [_question(1, "notes/missing.md", answer="yes")])
    monkeypatch.setattr(logging.root, "handlers", [])

    assert main(["ingest-answers", "--path", str(tmp_path)]) == 0
    logging.getLogger("athenaeum.answers").warning("a probe line")

    out = capsys.readouterr()
    assert re.search(r"total \d+\.\ds\.", out.out)
    assert re.search(r"^\d{4}-\d{2}-\d{2}T\S+ .*a probe line$", out.err, re.MULTILINE)


def test_the_help_text_names_the_run_lock_and_the_duration() -> None:
    reference = Path(__file__).parent.parent / "docs" / "reference" / "cli.md"
    section = reference.read_text(encoding="utf-8").split("## `athenaeum ingest-answers`")[1]
    section = section.split("\n## ")[0]
    assert "run lock" in section and "exits 75" in section and "seconds" in section
