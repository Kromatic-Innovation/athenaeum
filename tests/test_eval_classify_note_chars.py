# SPDX-License-Identifier: Apache-2.0
"""The note-length evaluation script, without a model (athenaeum#4308)."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "eval_classify_note_chars.py"
_SPEC = importlib.util.spec_from_file_location("eval_classify_note_chars", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
script = importlib.util.module_from_spec(_SPEC)
sys.modules["eval_classify_note_chars"] = script
_SPEC.loader.exec_module(script)

_PEOPLE = {
    "zq000001": r"Quillon Vastrade takes[^.]*\.",
    "zq000002": r"Mirela Okonvar moves[^.]*\.",
}


class _Model:
    """Answers right for what it is shown, unless told to name something in the log."""

    def __init__(self, junk: bool = False) -> None:
        self.junk = junk
        self.sent: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **params: Any) -> Any:
        self.sent.append(params)
        asked = params["messages"][0]["content"]
        shown = asked.split("<user_document>")[1].split("</user_document>")[0]
        found = [
            {"name": name, "entity_type": "project", "observations": "Said."}
            for name in ("Marrowgate Ledger", "Thornhollow Harbour")
            if name in shown
        ]
        if self.junk and "Build output" in shown:
            found.append({"name": "Unit 7", "entity_type": "project", "observations": "Built."})
        for uid, fact in _PEOPLE.items():
            said = re.search(fact, shown)
            if said and uid in asked:
                found.append({"candidate_uid": uid, "observations": said[0]})
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps(found))],
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=4000, output_tokens=200),
        )


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> _Model:
    made = _Model()
    monkeypatch.setattr("tests.evals.harness.build_live_client", lambda: made)
    return made


def test_without_run_it_sends_nothing_and_prints_a_cost(
    model: _Model, capsys: pytest.CaptureFixture[str]
) -> None:
    assert script.main([]) == 0

    said = capsys.readouterr().out
    cost = re.search(r"about \$([\d.]+)", said)
    assert cost and float(cost[1]) > 0 and "Nothing was sent" in said
    assert model.sent == []


def test_a_model_that_answers_right_passes_every_rule(
    model: _Model, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "result.json"

    assert script.main(["--run", "--trials", "1", "--max-usd", "50", "--out", str(out)]) == 0

    assert "FAIL" not in capsys.readouterr().out
    late = {
        (r["case"], r["arm"]): r["got"]["late"]
        for r in json.loads(out.read_text())
        if "late" in r["got"]
    }
    assert late[("new-thing-at-11000", 12000)] and not late[("new-thing-at-11000", 4000)]


def test_a_model_that_names_things_in_a_log_fails(
    model: _Model, capsys: pytest.CaptureFixture[str]
) -> None:
    model.junk = True

    assert script.main(["--run", "--trials", "1", "--max-usd", "50"]) == 1
    assert "FAIL build log" in capsys.readouterr().out


def test_it_stops_before_the_money_limit(model: _Model, capsys: pytest.CaptureFixture[str]) -> None:
    assert script.main(["--run", "--max-usd", "0.05"]) == 3

    assert 0 < len(model.sent) < 20
    assert "Stopped at the money limit" in capsys.readouterr().out


def test_it_refuses_the_real_cache_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", "~/.cache/athenaeum")

    with pytest.raises(SystemExit) as stopped:
        script.main([])

    assert stopped.value.code == 2
