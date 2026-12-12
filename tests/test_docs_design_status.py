"""Documents must not describe commands or states that do not exist (athenaeum#3392)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DESIGN = REPO_ROOT / "docs" / "design"

#: ``Status:`` at the start of a line. The house format wraps it in bold
#: (``**Status:**``, ``**Status: SHIPPED.**``) and some pages quote it
#: (``> **Status:``), so leading ``>`` and ``*`` markers are allowed.
_STATUS_LINE = re.compile(r"^[>\s]*\**Status\b[:*]")

#: ``athenaeum query`` / ``athenaeum remember`` used as a command. ``query-topics``
#: is a real command, so a word character or hyphen after ``query`` does not match.
#: ``\s+`` also catches a command wrapped across a line break.
_DEAD_COMMAND = re.compile(r"athenaeum\s+(?:query|remember)(?![-\w])")

_EXEMPT = {"CHANGELOG.md", "CHANGELOG-archive.md"}
_EXEMPT_DIRS = ("docs/measurements/",)


def test_every_design_doc_has_a_status_line_in_its_first_ten_lines() -> None:
    missing = []
    for path in sorted(DESIGN.glob("*.md")):
        head = path.read_text(encoding="utf-8").splitlines()[:10]
        if not any(_STATUS_LINE.match(line) for line in head):
            missing.append(path.name)
    assert not missing, f"design docs without a Status: line in the first ten lines: {missing}"


def _tracked_markdown() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "*.md"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [REPO_ROOT / rel for rel in out.splitlines() if (REPO_ROOT / rel).is_file()]


def _is_generated(text: str) -> bool:
    return "GENERATED" in "\n".join(text.splitlines()[:6])


def test_no_hand_written_markdown_tells_the_reader_to_run_a_missing_command() -> None:
    hits = []
    for path in _tracked_markdown():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in _EXEMPT or rel.startswith(_EXEMPT_DIRS):
            continue
        text = path.read_text(encoding="utf-8")
        if _is_generated(text):
            continue
        for m in _DEAD_COMMAND.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            hits.append(f"{rel}:{line}")
    assert not hits, f"commands that do not exist: {hits}"


def test_dead_command_pattern_distinguishes_real_commands() -> None:
    assert _DEAD_COMMAND.search("run `athenaeum query person`")
    assert _DEAD_COMMAND.search("`athenaeum\n   remember` writes")
    assert not _DEAD_COMMAND.search("`athenaeum query-topics` extracts topics")
