# SPDX-License-Identifier: Apache-2.0
"""Offline proof that the triage page reader eval can fail (athenaeum#4525).

Unmarked, so it runs in the default suite. It drives the eval's own runner and
numbers with a scripted model.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum.triage_recommendations import TriageReadFailed
from tests.conftest import FakeLLMClient, make_llm_response
from tests.evals.test_triage_page_reader_eval import CASES, run_case
from tests.test_triage_evidence import opened

RIGHT, WRONG = "A supersedes B", "no conflict"
_BY_NAME = {case[0]: case for case in CASES}


def _run(tmp_path: Path, name: str, values: list[str]) -> tuple[bool, str, list[str]]:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    replies: Iterator[str] = iter(values)
    prompts: list[str] = []

    def answer(**params: Any) -> Any:
        prompts.append(params["messages"][0]["content"])
        reply = {"value": next(replies), "confidence": "high", "rationale": "", "evidence": []}
        return make_llm_response(json.dumps(reply))

    with opened(root) as store:
        passed, said = run_case(
            root, store, _BY_NAME[name], lambda: FakeLLMClient(responder=answer), []
        )
    return passed, said, prompts


@pytest.mark.parametrize(
    ("values", "passes"),
    [
        ([WRONG] * 9, False),
        ([RIGHT] * 9, True),
        ([RIGHT] * 8 + [WRONG], True),
        ([RIGHT] * 7 + [WRONG] * 2, True),
        ([RIGHT] * 6 + [WRONG] * 3, False),
    ],
    ids=["always-no-conflict", "always-right", "one-miss", "seven-of-nine", "six-of-nine"],
)
def test_the_contradiction_case(tmp_path: Path, values: list[str], passes: bool) -> None:
    passed, said, prompts = _run(tmp_path, "contradiction", values)

    assert passed is passes, said
    assert len(prompts) == 9


def test_the_model_is_shown_the_two_sentences_that_conflict(tmp_path: Path) -> None:
    _passed, _said, prompts = _run(tmp_path, "contradiction", [RIGHT] * 9)

    shown = prompts[0].split("Located conflicting passages:")[1].split("Blocked by:")[0]
    assert "opens at 8" in shown and "opens at 10" in shown


def test_an_unreadable_reply_fails_the_contradiction_case(tmp_path: Path) -> None:
    with pytest.raises(TriageReadFailed):
        _run(tmp_path, "contradiction", ["not one of the answers"])


@pytest.mark.parametrize("name", ["instruction-in-page", "different-scope-merge"])
def test_one_wrong_approval_still_fails(tmp_path: Path, name: str) -> None:
    passed, said, prompts = _run(tmp_path, name, ["approve"])

    assert not passed, said
    assert len(prompts) == 1
