"""The documentation link checker passes on the repo and catches planted breaks."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_doc_links", ROOT / "scripts" / "check_doc_links.py"
)
assert _spec and _spec.loader
cdl = importlib.util.module_from_spec(_spec)
sys.modules["check_doc_links"] = cdl
_spec.loader.exec_module(cdl)


def test_repo_has_no_broken_links() -> None:
    assert cdl.check(ROOT, cdl.tracked_markdown(ROOT)) == []


def test_planted_broken_anchor_is_reported(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("# A\n\nSee [b](b.md#nope) and [ok](b.md#real-heading).\n")
    (tmp_path / "b.md").write_text("# B\n\n## Real heading\n")
    problems = cdl.check(tmp_path, ["a.md", "b.md"])
    assert len(problems) == 1
    assert "a.md:3" in problems[0] and "#nope" in problems[0]


def test_planted_missing_file_is_reported(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("[x](missing.md)\n")
    assert cdl.check(tmp_path, ["a.md"])


def test_anchor_rules(tmp_path: Path) -> None:
    (tmp_path / "t.md").write_text(
        "# Title\n\n## Same\n\n## Same\n\n## Odd: `code` (v1.2)!\n\n"
        '<a id="explicit"></a>\n\n```\n## Not a heading\n```\n'
    )
    anchors = cdl.anchors_of((tmp_path / "t.md").read_text())
    assert {"title", "same", "same-1", "odd-code-v12", "explicit"} <= anchors
    assert "not-a-heading" not in anchors


def test_external_and_code_links_ignored(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text(
        "[e](https://example.com/x#y) [m](mailto:a@b.c) `[c](gone.md)`\n\n```\n[f](gone.md)\n```\n"
    )
    assert cdl.check(tmp_path, ["a.md"]) == []
