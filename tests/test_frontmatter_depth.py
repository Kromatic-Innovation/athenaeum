# SPDX-License-Identifier: Apache-2.0
"""Front matter nested very deep is unreadable, and does not end the process."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import athenaeum
from athenaeum import models, page_recompile, relevance_policy, repair
from athenaeum.storage import dir_view
from tests.environ_support import child_environ
from tests.store_support import open_test_store

_CHILD = """
import sys
from athenaeum import models

n = 100_000
block = {"flow": "name: " + "[" * n + "]" * n, "dash": "- " * n + "x"}[sys.argv[1]]
text = "---\\n" + block + "\\n---\\nbody\\n"
assert models.parse_frontmatter(text) == ({}, text)
assert models.parse_frontmatter_selective(text, ["name"]) == ({}, text)
assert models.has_unreadable_frontmatter(text)
"""


@pytest.mark.parametrize("form", ["flow", "dash"])
def test_a_block_nested_a_hundred_thousand_deep_is_unreadable(form: str) -> None:
    """In a child process: a failure here is a crash, which would end the test run."""
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, form],
        env=child_environ({"PYTHONPATH": str(Path(athenaeum.__file__).parents[1])}),
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert done.returncode == 0, done.stderr[-2000:]


@pytest.mark.parametrize(
    "block, deep",
    [
        ("a: " + "[" * 1001 + "]" * 1001, True),
        ("a: " + "{a: " * 1001 + "}" * 1001, True),
        ("- " * 1001 + "x", True),
        ("? " * 1001 + "x", True),
        ("".join(" " * i + "a:\n" for i in range(1002)), True),
        ("a: " + "[" * 999 + "]" * 999, False),
        ("a: " + "x" * 5000, False),
        ("".join(f"- item {i}\n" for i in range(500)), False),
    ],
    ids=["flow-seq", "flow-map", "dashes", "keys", "indent", "under", "long", "list"],
)
def test_the_bound_counts_every_way_of_nesting(block: str, deep: bool) -> None:
    assert models._too_deep_for_c(block) is deep


def test_a_shallow_block_over_the_bound_is_still_read() -> None:
    """Brackets in quoted text overcount; the slow loader reads such a block."""
    block = 'name: "' + "[x] " * 1100 + '"\ntype: note'
    assert models._too_deep_for_c(block)
    text = f"---\n{block}\n---\n"

    assert models.parse_frontmatter(text)[0]["type"] == "note"
    assert models.parse_frontmatter_selective(text, ["type"])[0] == {"type": "note"}


def test_a_deep_block_is_refused_as_any_other_yaml_error() -> None:
    with pytest.raises(yaml.YAMLError):
        models._safe_load_frontmatter("a: " + "[" * 5000 + "]" * 5000)


def _merge_chain(length: int) -> str:
    """Valid YAML, a few levels deep, whose merge keys the constructor follows one by one."""
    links = "".join(f"- &m{i}\n  <<: *m{i - 1}\n" for i in range(1, length))
    return f"chain:\n- &m0\n  k: 1\n{links}<<: *m{length - 1}\ntype: note"


def test_a_chain_of_merge_keys_is_unreadable() -> None:
    block = _merge_chain(1100)
    assert not models._too_deep_for_c(block)
    text = f"---\n{block}\n---\nbody\n"

    assert models.parse_frontmatter(text) == ({}, text)
    assert models.parse_frontmatter_selective(text, ["k"]) == ({}, text)


_DEEP = "a: " + "[" * 5000 + "]" * 5000


def test_a_deep_page_is_malformed_to_the_recompile_scan() -> None:
    assert page_recompile._frontmatter_block_is_malformed(f"---\n{_DEEP}\n---\n")


def test_a_deep_block_does_not_parse_for_repair() -> None:
    assert repair._yaml_parses(_DEEP) is False


def test_the_tag_indent_repair_reports_a_deep_page_and_goes_on(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "deep.md").write_text(f"---\ntags:\n    - x\n{_DEEP}\n---\n", encoding="utf-8")

    report = repair.repair_tag_indent(open_test_store(tmp_path))

    assert [p.name for p, _ in report.errors] == ["deep.md"]
    assert report.errors[0][1].startswith("still_broken")


def test_the_source_backfill_reports_a_deep_page_and_goes_on(tmp_path: Path) -> None:
    (tmp_path / "scope").mkdir()
    (tmp_path / "scope" / "feedback_deep.md").write_text(
        f"---\n{_DEEP}\n---\nbody\n", encoding="utf-8"
    )

    report = repair.backfill_sources(dir_view(tmp_path))

    assert [message.split(":")[0] for _, message in report.errors] == [
        "unparseable_frontmatter"
    ]


def test_a_deep_block_in_a_policy_body_is_not_an_item_boundary() -> None:
    content = f"first\n---\n{_DEEP}\n---\nsecond\n"

    assert relevance_policy._split_markdown(content) is not None
