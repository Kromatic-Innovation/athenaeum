# SPDX-License-Identifier: Apache-2.0
"""Which note may join which page (athenaeum#4490). Code decides it, so no model is asked."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.models import parse_frontmatter
from athenaeum.page_labels import parse_labels
from tests.test_batch_mode import _open_stores  # noqa: F401  (autouse)
from tests.test_stricter_note import (
    SENTINEL,
    _compile,
    _env,  # noqa: F401  (autouse)
    _merge_requests,
    _note,
    _root,
)

DATA = yaml.safe_load((Path(__file__).parent / "data/label_pairs/pairs.yaml").read_text())
RULE = parse_labels(
    {
        "labels": {
            "order": DATA["order"],
            "unlabelled": DATA["unlabelled"],
            "private_part": {"store": "vault"},
        }
    }
)


def _text(label: str | None) -> str:
    line = "" if label is None else f"access: {label}\n"
    return f"---\nuid: a\n{line}---\n\nText.\n"


@pytest.mark.parametrize("case", DATA["cases"], ids=lambda c: f"{c['note']}-onto-{c['page']}")
def test_label_pair(case: dict[str, Any]) -> None:
    assert RULE is not None
    assert RULE.joins(_text(case["note"]), _text(case["page"])) is case["joins"]


@pytest.mark.parametrize("case", DATA["texts"], ids=lambda c: c["name"])
def test_what_a_note_says_its_label_is(case: dict[str, Any]) -> None:
    assert RULE is not None
    assert RULE.of(case["text"]) == case["label"]


@pytest.mark.parametrize("case", DATA["new_pages"], ids=lambda c: f"{c['note']}-{c['proposed']}")
def test_the_label_of_a_new_page(case: dict[str, Any]) -> None:
    assert RULE is not None
    made = RULE.no_looser(_text(case["proposed"]), RULE.read(_text(case["note"])))
    assert parse_frontmatter(made)[0]["access"] == case["label"]


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_what_the_model_is_sent_for_a_looser_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [_note("zq000001", "confidential")])

    asked = _compile(root, monkeypatch, batch)

    assert not _merge_requests(asked)
    assert not [a for a in asked if "## Existing page content" in a and SENTINEL in a]
