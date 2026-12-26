# SPDX-License-Identifier: Apache-2.0
"""A description that names only an ended job is replaced (athenaeum#4290)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.cli import main
from athenaeum.models import parse_frontmatter
from athenaeum.search import build_fts5_index, query_fts5_index
from athenaeum.storage import facade_for

ENDED = "  - organization_name: Northwind Labs\n    title: Program lead\n    current: false\n"


def _page(
    root: Path,
    description: str = "description: Program lead at Northwind Labs.\n",
    company: str = "current_company: Vale Advisory\n",
    history: str = ENDED,
) -> Path:
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    path = root / "wiki" / "rowan-vale.md"
    path.write_text(
        f"---\ntype: person\nname: Rowan Vale\n{description}"
        f"current_title: Independent advisor\n{company}"
        f"apollo_employment_history:\n{history}---\nA person.\n",
        encoding="utf-8",
    )
    return path


def _run(root: Path, *extra: str) -> int:
    return main(["description", "backfill", "--stale", "--path", str(root), *extra])


@pytest.mark.parametrize(
    "description",
    [
        "description: Program lead at Northwind Labs.\n",
        'description: "Program lead at\n  Northwind Labs."\n',
        "description: >-\n  Program lead at\n  Northwind Labs.\n",
    ],
    ids=["plain", "folded", "block"],
)
def test_the_current_role_replaces_an_ended_one_and_the_old_text_is_kept(
    description: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = _page(tmp_path, description)
    before, body = parse_frontmatter(page.read_text(encoding="utf-8"))

    assert _run(tmp_path, "--apply") == 0

    after, new_body = parse_frontmatter(page.read_text(encoding="utf-8"))
    assert after == {
        **before,
        "description": "Independent advisor at Vale Advisory.",
        "description_previous": before["description"],
    }
    assert new_body == body
    assert "rowan-vale.md" in capsys.readouterr().out


@pytest.mark.parametrize(
    "description",
    [
        "description: Advisor at Vale Advisory, formerly Northwind Labs.\n",
        "description: A person who advises founders.\n",
    ],
    ids=["names-both", "names-neither"],
)
def test_a_description_naming_both_or_neither_is_not_changed(
    description: str, tmp_path: Path
) -> None:
    page = _page(tmp_path, description)
    before = page.read_bytes()

    assert _run(tmp_path, "--apply") == 0

    assert page.read_bytes() == before


@pytest.mark.parametrize(
    ("company", "history"),
    [
        ("", ENDED),
        (
            "current_company: Vale Advisory\n",
            ENDED + "  - organization_name: Northwind Labs\n    current: true\n",
        ),
        ("current_company: Vale Advisory\n", "  - organization_name: Northwind Labs\n"),
    ],
    ids=["no-current-company", "also-a-current-entry", "not-said-to-have-ended"],
)
def test_a_page_that_does_not_say_the_job_ended_is_not_changed(
    company: str, history: str, tmp_path: Path
) -> None:
    page = _page(tmp_path, company=company, history=history)
    before = page.read_bytes()

    assert _run(tmp_path, "--apply") == 0

    assert page.read_bytes() == before


def test_a_dry_run_lists_the_page_and_a_second_run_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = _page(tmp_path)
    before = page.read_bytes()

    assert _run(tmp_path) == 0
    out = capsys.readouterr().out
    assert page.read_bytes() == before
    assert "stale descriptions: 1" in out and "dry run: nothing written" in out
    assert "'Independent advisor at Vale Advisory.'" in out

    assert _run(tmp_path, "--apply") == 0
    once = page.read_bytes()
    capsys.readouterr()
    assert _run(tmp_path, "--apply") == 0
    assert page.read_bytes() == once
    assert "stale descriptions: 0" in capsys.readouterr().out


def test_the_next_index_refresh_serves_the_new_text(tmp_path: Path) -> None:
    root, cache = tmp_path / "knowledge", tmp_path / "cache"
    _page(root)
    store = facade_for(root, {})
    build_fts5_index(store, cache)
    assert query_fts5_index("independent advisor", cache) == []

    assert _run(root, "--apply") == 0
    build_fts5_index(store, cache)

    assert [hit[0] for hit in query_fts5_index("independent advisor", cache)] == [
        "rowan-vale.md"
    ]
