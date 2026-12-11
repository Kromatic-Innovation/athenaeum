# SPDX-License-Identifier: Apache-2.0
"""Tests for scripts/eval_open_weight_backend.py (athenaeum#2314)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "eval_open_weight_backend.py"
_spec = importlib.util.spec_from_file_location("eval_open_weight_backend", _PATH)
assert _spec and _spec.loader
mod = importlib.util.module_from_spec(_spec)
sys.modules["eval_open_weight_backend"] = mod
_spec.loader.exec_module(mod)


def _fake_post(reply: str, *, done_reason: str = "stop"):
    calls: list[dict[str, Any]] = []

    def post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        calls.append({"url": url, "payload": payload})
        return {
            "message": {"role": "assistant", "content": reply},
            "prompt_eval_count": 120,
            "eval_count": 9,
            "done_reason": done_reason,
        }

    return post, calls


def test_adapter_sends_system_and_user_and_shapes_response() -> None:
    post, calls = _fake_post('{"claim_kind": "fact"}')
    client = mod.OllamaMessagesClient("m:1", "http://h:1/", post=post)
    resp = client.messages.create(
        model="ignored",
        max_tokens=64,
        thinking={"type": "disabled"},
        system=[{"type": "text", "text": "SYS-A"}, {"type": "text", "text": "SYS-B"}],
        messages=[{"role": "user", "content": "hello"}],
    )
    sent = calls[0]["payload"]
    assert calls[0]["url"] == "http://h:1/api/chat"
    assert sent["model"] == "m:1"
    assert sent["messages"][0] == {"role": "system", "content": "SYS-A\n\nSYS-B"}
    assert sent["messages"][1] == {"role": "user", "content": "hello"}
    assert sent["options"] == {"temperature": 0, "num_predict": 64}
    assert resp.content[0].type == "text"
    assert resp.content[0].text == '{"claim_kind": "fact"}'
    assert (resp.usage.input_tokens, resp.usage.output_tokens) == (120, 9)
    assert resp.stop_reason == "end_turn"


def test_adapter_reports_truncation() -> None:
    post, _ = _fake_post("{", done_reason="length")
    client = mod.OllamaMessagesClient("m", post=post)
    resp = client.messages.create(
        max_tokens=1, system="s", messages=[{"role": "user", "content": "x"}]
    )
    assert resp.stop_reason == "max_tokens"


def test_adapter_works_with_production_text_helper() -> None:
    from athenaeum.models import cache_usage_counts
    from athenaeum.provider import response_text

    post, _ = _fake_post("answer")
    resp = mod.OllamaMessagesClient("m", post=post).messages.create(
        system="s", messages=[{"role": "user", "content": [{"type": "text", "text": "x"}]}]
    )
    assert response_text(resp) == "answer"
    assert cache_usage_counts(resp) == (120, 9, 0, 0)


def _row(task: str, truth: str, cur: str, opn: str) -> Any:
    return mod.CaseRow(task, "c", truth, cur, 1.0, opn, 2.0)


def test_false_merges_count_only_equivalent_on_non_duplicates() -> None:
    rows = [
        _row("comparator", "equivalent", "equivalent", "equivalent"),
        _row("comparator", "compatible", "compatible", "equivalent"),
        _row("comparator", "conflicting", "equivalent", "conflicting"),
    ]
    cur = mod.arm_stats(rows, "current")
    opn = mod.arm_stats(rows, "open")
    assert cur["non_duplicate_pairs"] == 2
    assert cur["false_merges"] == 1
    assert opn["false_merges"] == 1
    assert opn["correct"] == 2


def test_verdict_fails_on_false_merge_ceiling() -> None:
    ck = {"current": {"accuracy": 0.8}, "open": {"accuracy": 0.8}}
    cmp = {
        "current": {"accuracy": 0.9, "false_merges": 3},
        "open": {"accuracy": 0.9, "false_merges": 3, "non_duplicate_pairs": 100},
    }
    checks = dict(mod.verdict(ck, cmp, majority=0.6))
    assert all(list(checks.values())[:2])
    assert list(checks.values())[2] is False  # 3 > 2% of 100


def test_verdict_requires_beating_majority_baseline() -> None:
    ck = {"current": {"accuracy": 0.6}, "open": {"accuracy": 0.6}}
    cmp = {
        "current": {"accuracy": 0.9, "false_merges": 0},
        "open": {"accuracy": 0.9, "false_merges": 0, "non_duplicate_pairs": 10},
    }
    assert list(dict(mod.verdict(ck, cmp, majority=0.6)).values())[0] is False


def test_verdict_passes_at_exact_boundaries() -> None:
    # current - 0.05 is the lowest passing score on both accuracy checks;
    # 2 of 100 non-duplicates is exactly the 2% false-merge ceiling.
    ck = {"current": {"accuracy": 0.75}, "open": {"accuracy": 0.70}}
    cmp = {
        "current": {"accuracy": 0.975, "false_merges": 2},
        "open": {"accuracy": 0.925, "false_merges": 2, "non_duplicate_pairs": 100},
    }
    checks = mod.verdict(ck, cmp, majority=0.26)
    assert [ok for _name, ok in checks] == [True, True, True]


def test_run_comparator_drives_production_function_with_stub_client() -> None:
    from athenaeum.comparator import page_from_text

    class _Client:
        def __init__(self, replies: list[str]) -> None:
            self._replies = iter(replies)
            self.messages = self

        def create(self, **_params: Any) -> Any:
            text = next(self._replies)
            return mod.SimpleNamespace(
                content=[mod.SimpleNamespace(type="text", text=text)],
                usage=mod.SimpleNamespace(
                    input_tokens=1,
                    output_tokens=1,
                    cache_creation_input_tokens=0,
                    cache_read_input_tokens=0,
                ),
                stop_reason="end_turn",
                model="stub",
            )

    def _pair(verdict: str) -> Any:
        return mod.SimpleNamespace(
            claude_verdict=verdict,
            page_a=page_from_text("a", "---\nname: a\n---\nalpha"),
            page_b=page_from_text("b", "---\nname: b\n---\nbeta"),
        )

    pairs = [_pair("duplicate"), _pair("specialization")]
    current = _Client(['{"content_relation": "equivalent"}', '{"content_relation": "conflicting"}'])
    # The open arm merges the `specialization` pair, then returns unparsable text.
    open_client = _Client(['{"content_relation": "equivalent"}', "not json"])
    rows = mod.run_comparator(pairs, current, open_client)
    assert [r.truth for r in rows] == ["equivalent", "other:specialization"]
    assert [r.current for r in rows] == ["equivalent", "conflicting"]
    assert [r.open for r in rows] == ["equivalent", "unavailable"]
    stats = mod.arm_stats(rows, "open")
    assert stats["failed"] == 1
    assert stats["non_duplicate_pairs"] == 1
    assert stats["false_merges"] == 0
