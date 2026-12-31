# SPDX-License-Identifier: Apache-2.0
"""A page split off a labelled page keeps its label, under any label key (athenaeum#4490)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from athenaeum.page_recompile_apply import write_apply
from athenaeum.page_recompile_queue import VERDICT_APPROVE
from tests.test_page_recompile_shared_content import (
    _config,
    _read_meta,
    _seed,
    _shared_plan,
    _wiki_store,
    wiki,  # noqa: F401  (fixture)
)
from tests.test_stricter_note import CONFIG


@pytest.mark.parametrize("key", ["access", "sensitivity"])
def test_a_shared_page_keeps_the_source_label(wiki: Path, key: str) -> None:  # noqa: F811
    for path in _seed(wiki):
        text = path.read_text(encoding="utf-8")
        text = text.replace("access: internal\n", "")
        path.write_text(
            text.replace("---\n", f"---\n{key}: confidential\n", 1), encoding="utf-8"
        )
    _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])
    config: dict[str, Any] = _config(shared_type="reference")
    stricter = copy.deepcopy(CONFIG)
    stricter["privacy"]["labels"]["key"] = key
    config = {**stricter, "librarian": config["librarian"]}

    outcome = write_apply(
        _wiki_store(wiki), plan_id=plan_id, config=config, verdict=VERDICT_APPROVE
    )

    assert outcome.ok, (outcome.reason, outcome.issues)
    (uid,) = outcome.created_uids
    (made,) = [m for m in map(_read_meta, wiki.glob("*.md")) if m.get("uid") == uid]
    assert made[key] == "confidential"
