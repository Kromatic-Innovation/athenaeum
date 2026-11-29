"""Versioning docs agree: one MINOR rule, valid links, CHANGELOG heading order."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATED_ORDER = ["Removed", "Changed", "Added", "Fixed", "Security"]
MINOR_ANCHOR = "what-makes-a-release-minor"


def _unreleased() -> str:
    text = (ROOT / "CHANGELOG.md").read_text()
    start = text.index("## [Unreleased]")
    end = text.index("\n## [", start + 1)
    return text[start:end]


def test_stated_order_matches_changelog_preamble() -> None:
    text = (ROOT / "CHANGELOG.md").read_text()
    stated = re.search(
        r"in\s+this order and only the ones that apply: (.*?)\. Each heading", text, re.S
    )
    assert stated
    names = re.findall(r"### (\w+)", stated.group(1))
    assert names == STATED_ORDER


def test_unreleased_headings_follow_stated_order() -> None:
    headings = re.findall(r"(?m)^### (\w+)$", _unreleased())
    assert len(headings) == len(set(headings)), "each heading appears once"
    assert headings == [h for h in STATED_ORDER if h in headings]


def test_no_docs_notes_under_fixed() -> None:
    fixed = re.search(r"(?ms)^### Fixed\n(.*?)(?=^### |\Z)", _unreleased())
    if not fixed:  # a release cut leaves [Unreleased] empty
        return
    assert not [ln for ln in fixed.group(1).splitlines() if ln.startswith("- Docs:")]


def test_minor_rule_stated_once_in_contributing() -> None:
    phrase = "`### Added` heading"
    for name in ("AGENTS.md", "docs/guides/stability.md"):
        assert phrase not in (ROOT / name).read_text(), name
    assert phrase in (ROOT / "CONTRIBUTING.md").read_text()


def test_links_to_minor_section_resolve() -> None:
    contributing = (ROOT / "CONTRIBUTING.md").read_text()
    assert re.search(rf"(?m)^### {re.escape('What makes a release MINOR')}$", contributing)
    for name, target in (
        ("AGENTS.md", f"CONTRIBUTING.md#{MINOR_ANCHOR}"),
        ("docs/guides/stability.md", f"../../CONTRIBUTING.md#{MINOR_ANCHOR}"),
    ):
        assert f"]({target})" in (ROOT / name).read_text(), name


def test_contributing_has_no_per_merge_bump_or_deployment_specifics() -> None:
    text = (ROOT / "CONTRIBUTING.md").read_text()
    for banned in ("bump version", "local-deploys", "hestia redeploy"):
        assert banned not in text, banned
