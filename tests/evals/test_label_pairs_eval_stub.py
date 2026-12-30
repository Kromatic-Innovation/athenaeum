# SPDX-License-Identifier: Apache-2.0
"""Which note may join which page (athenaeum#4490). Code decides it, so no model is asked."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.page_labels import parse_labels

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
