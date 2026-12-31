# SPDX-License-Identifier: Apache-2.0
"""Claude Code and CLI adapters for the decision queue (athenaeum#2532).

Covers the ``athenaeum-claude-hook`` SessionStart mode and the interactive
``athenaeum decisions review`` terminal loop.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

import athenaeum.claude_code_adapter as adapter
from athenaeum import _cmd_decisions
from athenaeum.cli import main as cli_main

_QUESTION = (
    "# Pending Questions\n\n"
    '## [2026-07-01] Entity: "Acme Corp" (from sessions/x.md)\n'
    "- [ ] Is Acme still Series A?\n"
    "**Conflict type**: principled\n"
    "**Description**: two conflicting statements\n"
)


@pytest.fixture
def knowledge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(root))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for marker in ("GROK_HOOK_EVENT", "CURSOR_VERSION"):
        monkeypatch.delenv(marker, raising=False)
    return root


def _fire_hook(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: dict[str, Any],
    argv: list[str] | None = None,
) -> tuple[int, str, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    rc = adapter.main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


class TestSessionStartHook:
    def test_emits_headline_when_actionable(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (knowledge / "wiki" / "_pending_questions.md").write_text(_QUESTION, encoding="utf-8")
        rc, out, err = _fire_hook(
            monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": "s1"}
        )
        assert rc == 0 and err == ""
        envelope = json.loads(out)  # exactly one JSON line
        specific = envelope["hookSpecificOutput"]
        assert specific["hookEventName"] == "SessionStart"
        assert specific["additionalContext"] == "1 decision needs you — 1 question"
        assert "\n" not in specific["additionalContext"]
        assert "Acme" not in out  # a headline, never a page body

    def test_argv_flag_selects_the_mode(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (knowledge / "wiki" / "_pending_questions.md").write_text(_QUESTION, encoding="utf-8")
        rc, out, _ = _fire_hook(monkeypatch, capsys, {}, argv=["--session-start"])
        assert rc == 0
        assert json.loads(out)["hookSpecificOutput"]["hookEventName"] == "SessionStart"

    def test_console_script_argv_selects_the_mode(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The installed console script calls main() with no arguments, so the
        # flag must be read from sys.argv, not only from an explicit argv.
        (knowledge / "wiki" / "_pending_questions.md").write_text(_QUESTION, encoding="utf-8")
        monkeypatch.setattr("sys.argv", ["athenaeum-claude-hook", "--session-start"])
        rc, out, _ = _fire_hook(monkeypatch, capsys, {})
        assert rc == 0
        assert json.loads(out)["hookSpecificOutput"]["hookEventName"] == "SessionStart"

    def test_emits_nothing_when_nothing_actionable(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out, err = _fire_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart"})
        assert (rc, out, err) == (0, "", "")

    def test_no_recall_or_witness_side_effects(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def boom(*_a: Any, **_k: Any) -> Any:
            raise AssertionError("SessionStart must not run the per-turn path")

        monkeypatch.setattr(adapter, "_witness_turn", boom)
        monkeypatch.setattr(adapter, "_recall_for_turn", boom)
        rc, out, _ = _fire_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart"})
        assert (rc, out) == (0, "")

    def test_failure_exits_zero_and_prints_nothing(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def boom(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("store unreadable")

        monkeypatch.setattr(adapter, "_session_start_headline", boom)
        rc, out, err = _fire_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart"})
        assert (rc, out, err) == (0, "", "")

    def test_foreign_host_guard_still_applies(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (knowledge / "wiki" / "_pending_questions.md").write_text(_QUESTION, encoding="utf-8")
        monkeypatch.setenv("CURSOR_VERSION", "1.0")
        rc, out, _ = _fire_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart"})
        assert (rc, out) == (0, "")

    def test_kill_switch_silences_it(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (knowledge / "wiki" / "_pending_questions.md").write_text(_QUESTION, encoding="utf-8")
        monkeypatch.setenv("ATHENAEUM_DISABLED", "all")
        rc, out, _ = _fire_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart"})
        assert (rc, out) == (0, "")

    def test_prompt_mode_envelope_is_unchanged(self) -> None:
        envelope = json.loads(adapter._hook_output("ctx"))
        assert envelope["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"


def _scripted(replies: list[str]) -> Any:
    seen: list[str] = []

    def fake_input(prompt: str = "") -> str:
        seen.append(prompt)
        if not replies:
            raise EOFError
        return replies.pop(0)

    fake_input.prompts = seen  # type: ignore[attr-defined]
    return fake_input


def _review(knowledge: Path, replies: list[str]) -> tuple[int, Any]:
    import argparse

    fake = _scripted(replies)
    args = argparse.Namespace(path=knowledge)
    return _cmd_decisions._cmd_review(args, input_fn=fake), fake


def _answer_files(knowledge: Path) -> list[Path]:
    return sorted((knowledge / "raw" / "answers").glob("*"))


class TestReviewLoop:
    def test_renders_numbered_options_recommended_first_and_answers(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (knowledge / "wiki" / "_pending_questions.md").write_text(_QUESTION, encoding="utf-8")
        rc, fake = _review(knowledge, ["my resolution"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "Acme" in out and "[1/1] question" in out
        assert "1 answered, 0 skipped, 0 refused" in out
        files = _answer_files(knowledge)
        assert len(files) == 1
        text = files[0].read_text(encoding="utf-8")
        assert "my resolution" in text
        assert "cli" in text and "tty" in text
        assert "sha256:" in text  # the shown fingerprint rode along

    def test_option_item_numbering_and_recommended_first(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        item = {
            "id": "merge-1",
            "type": "merge",
            "summary": "Merge?",
            "fingerprint": "sha256:abc",
            "presentation": {
                "context": "Two pages look like one.",
                "job": "Decide whether to merge them.",
                "options": [
                    {"value": "reject", "label": "Keep apart", "pros": ["safe"], "cons": []},
                    {"value": "approve", "label": "Merge", "pros": [], "cons": ["hard to undo"]},
                ],
                "recommendation": {"value": "approve", "rationale": "same entity"},
            },
        }
        options = _cmd_decisions._review_render(item, 1, 1)
        out = capsys.readouterr().out
        assert [o["value"] for o in options] == ["approve", "reject"]
        assert "  1. Merge [approve] (recommended)" in out
        assert "  2. Keep apart [reject]" in out
        assert "Recommended because: same entity" in out
        assert "+ safe" in out and "- hard to undo" in out

    def test_choice_submits_verdict_fingerprint_and_channel(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        item = {
            "id": "merge-1",
            "type": "merge",
            "fingerprint": "sha256:abc",
            "presentation": {
                "options": [
                    {"value": "reject", "label": "Keep apart"},
                    {"value": "approve", "label": "Merge"},
                ],
                "recommendation": {"value": "approve", "rationale": "r"},
            },
        }
        monkeypatch.setattr(
            "athenaeum.decision_digest.queue_digest",
            lambda *a, **k: {"actionable_now": [{"id": "merge-1"}]},
        )
        monkeypatch.setattr(_cmd_decisions, "list_pending_decisions", lambda *a, **k: [item])
        calls: list[Any] = []
        monkeypatch.setattr(_cmd_decisions, "_cmd_answer", lambda a: calls.append(a) or 0)
        rc, _ = _review(knowledge, ["1"])
        assert rc == 0
        (call,) = calls
        assert json.loads(call.answer) == {"verdict": "approve"}  # recommended is option 1
        assert (call.id, call.type) == ("merge-1", "merge")
        assert call.shown_fingerprint == "sha256:abc"
        assert (call.channel_host, call.channel_surface) == ("cli", "tty")

    @pytest.mark.parametrize(
        ("replies", "expected"),
        [
            (["2", "Acme Holdings"], [{"verdict": "rename", "name": "Acme Holdings"}]),
            (["2", ""], []),  # no name given: skipped, nothing written
        ],
    )
    def test_rename_asks_for_the_name_the_schema_requires(
        self,
        knowledge: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        replies: list[str],
        expected: list[dict[str, str]],
    ) -> None:
        item = {
            "id": "dp-1",
            "type": "dimension-proposal",
            "fingerprint": "sha256:abc",
            "presentation": {
                "options": [
                    {"value": "approve", "label": "Add"},
                    {"value": "rename", "label": "Add under another name"},
                    {"value": "reject", "label": "Leave"},
                ],
                "recommendation": {"value": "approve", "rationale": "r"},
            },
        }
        monkeypatch.setattr(
            "athenaeum.decision_digest.queue_digest",
            lambda *a, **k: {"actionable_now": [{"id": "dp-1"}]},
        )
        monkeypatch.setattr(_cmd_decisions, "list_pending_decisions", lambda *a, **k: [item])
        calls: list[Any] = []
        monkeypatch.setattr(_cmd_decisions, "_cmd_answer", lambda a: calls.append(a) or 0)
        rc, _ = _review(knowledge, replies)
        assert rc == 0
        assert [json.loads(c.answer) for c in calls] == expected

    def test_skip_and_quit_write_nothing(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (knowledge / "wiki" / "_pending_questions.md").write_text(_QUESTION, encoding="utf-8")
        rc, _ = _review(knowledge, [""])  # free-text item: Enter skips
        assert rc == 0 and "0 answered, 1 skipped" in capsys.readouterr().out
        rc, _ = _review(knowledge, ["/q"])
        assert rc == 0
        assert _answer_files(knowledge) == []

    def test_eof_quits_cleanly(self, knowledge: Path, capsys: pytest.CaptureFixture[str]) -> None:
        (knowledge / "wiki" / "_pending_questions.md").write_text(_QUESTION, encoding="utf-8")
        rc, _ = _review(knowledge, [])
        assert rc == 0 and _answer_files(knowledge) == []

    def test_option_prompt_rejects_bad_input_then_accepts_skip(self) -> None:
        options = [{"value": "a"}, {"value": "b"}]
        fake = _scripted(["9", "x", "S"])
        assert _cmd_decisions._review_prompt(options, fake) == ("skip", "")
        assert _cmd_decisions._review_prompt(options, _scripted(["2"])) == ("answer", "b")
        assert _cmd_decisions._review_prompt(options, _scripted(["Q"])) == ("quit", "")

    def test_empty_queue(self, knowledge: Path, capsys: pytest.CaptureFixture[str]) -> None:
        rc, _ = _review(knowledge, [])
        assert rc == 0 and "No decisions need you" in capsys.readouterr().out

    def test_refused_answer_sets_exit_one(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (knowledge / "wiki" / "_pending_questions.md").write_text(_QUESTION, encoding="utf-8")
        monkeypatch.setattr(_cmd_decisions, "_cmd_answer", lambda a: 1)
        rc, _ = _review(knowledge, ["text"])
        assert rc == 1 and "1 refused" in capsys.readouterr().out


class TestReviewCommand:
    def test_non_tty_stdin_exits_two_before_touching_the_store(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        rc = cli_main(["decisions", "review", "--path", str(knowledge)])
        captured = capsys.readouterr()
        assert rc == 2
        assert "needs a terminal" in captured.err
        assert captured.out == ""

    def test_tty_stdin_runs_the_loop(
        self, knowledge: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (knowledge / "wiki" / "_pending_questions.md").write_text(_QUESTION, encoding="utf-8")

        class _Tty(io.StringIO):
            def isatty(self) -> bool:
                return True

        monkeypatch.setattr("sys.stdin", _Tty(""))
        monkeypatch.setattr("builtins.input", _scripted([""]))
        rc = cli_main(["decisions", "review", "--path", str(knowledge)])
        assert rc == 0 and "0 answered, 1 skipped" in capsys.readouterr().out
