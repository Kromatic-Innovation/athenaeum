# SPDX-License-Identifier: Apache-2.0
"""Front matter nested very deep is unreadable, and does not end the process."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import athenaeum
from athenaeum import models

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
        env={"PYTHONPATH": str(Path(athenaeum.__file__).parents[1])},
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
