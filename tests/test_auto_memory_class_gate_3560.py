# SPDX-License-Identifier: Apache-2.0
"""A ``never`` rule on a content class applies to auto-memory notes (athenaeum#3560).

An auto-memory note declares no class and never reaches the post-classify gate,
so the class is asked for at intake, through the existing reasoning-tier category
call, and the note is judged by the same decision as any other fact.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum.drops import iter_drops
from athenaeum.relevance_classify import CLASS_CACHE_NAME, gate_auto_memory_classes
from athenaeum.relevance_policy_file import load_relevance_policy
from athenaeum.storage import facade_for
from tests.store_support import run_roots

from .test_relevance_classify import _close_stores, _store_at  # noqa: F401  (autouse fixture)
from .test_relevance_gate import _cache, _seed

CLASS_POLICY = (
    "| Class | Description |\n|---|---|\n"
    "| coding-workflow | How coding agents should work: when to commit, merge or branch. |\n\n"
    "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
    "| never | | class:coding-workflow | |\n"
)
NOTE = (
    "---\nname: Commit leftovers\ntype: feedback\noriginSessionId: s1\n---\n"
    "Always commit leftover work before ending a session.\n"
)
OTHER = (
    "---\nname: Garden\ntype: user\noriginSessionId: s2\n---\nLikes growing tomatoes.\n"
)


def _client(answers: dict[str, dict[str, str | None]]) -> MagicMock:
    """A client answering by a marker found in the fact text."""
    client = MagicMock()

    def create(**kwargs: object) -> MagicMock:
        text = json.dumps(kwargs["messages"])
        reply = {"category": None, "confidence": "high"}
        for marker, answer in answers.items():
            if marker in text:
                reply = answer
        resp = MagicMock()
        block = MagicMock()
        block.type = "text"
        block.text = json.dumps(reply)
        resp.content = [block]
        resp.usage = None
        return resp

    client.messages.create.side_effect = create
    return client


def _ctx(root: Path):
    from athenaeum.librarian import RunContext, TokenUsage

    ctx = RunContext(
        raw_root=root / "raw", wiki_root=root / "wiki", knowledge_root=root,
        dry_run=False, max_files=None, max_api_calls=None, max_runtime=None,
        cluster_only=False, merge_only=False, strict_budget=False, batch_mode=None,
        retire=None, push_after_run=None, pull_before_run=None, projects_root=None,
        install_signal_handlers=False, changed_paths=None, full_compile=False,
        now=datetime.now(timezone.utc), heartbeat=None, out_run_stats=None,
    )
    run_roots(ctx)
    ctx.config = {"recall": {"extra_intake_roots": ["raw/auto-memory"]}}
    ctx.usage = TokenUsage()
    ctx.run_deadline = None
    return ctx


def _seeded(tmp_path: Path, policy: str | None) -> tuple[Path, Path, Path]:
    root = _seed(tmp_path, policy)
    auto = root / "raw" / "auto-memory" / "_unscoped"
    auto.mkdir(parents=True)
    note = auto / "feedback_commit.md"
    note.write_text(NOTE)
    other = auto / "user_garden.md"
    other.write_text(OTHER)
    (root / "athenaeum.yaml").write_text("recall:\n  extra_intake_roots:\n    - raw/auto-memory\n")
    return root, note, other


def test_phase_drops_a_class_note_into_the_ledger_and_keeps_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.librarian import _run_auto_memory_phase

    root, note, other = _seeded(tmp_path, CLASS_POLICY)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(_cache(root)))
    ctx = _ctx(root)
    ctx.classify_client = _client({"commit leftover": {"category": "class:coding-workflow",
                                                       "confidence": "high"}})
    _run_auto_memory_phase(ctx)

    assert note.exists() and other.exists()
    rows = iter_drops(facade_for(root))
    assert [r.raw_ref for r in rows] == ["auto-memory/_unscoped/feedback_commit.md"]
    assert rows[0].reason.startswith("relevance-policy: never tag=class:coding-workflow")
    assert (_cache(root) / CLASS_CACHE_NAME).exists()


def test_answers_are_cached_so_a_second_run_asks_nothing(tmp_path: Path) -> None:
    root, note, other = _seeded(tmp_path, CLASS_POLICY)
    policy = load_relevance_policy(_store_at(root))
    client = _client({"commit leftover": {"category": "class:coding-workflow",
                                          "confidence": "high"}})
    files = [MagicMock(path=note), MagicMock(path=other)]
    kept, refused = gate_auto_memory_classes(
        files, policy, client=client, cache_dir=_cache(root)
    )
    assert [a.path for a in kept] == [other] and [a.path for a, _ in refused] == [note]
    calls = client.messages.create.call_count
    assert calls == 2
    kept2, refused2 = gate_auto_memory_classes(
        files, policy, client=client, cache_dir=_cache(root)
    )
    assert client.messages.create.call_count == calls
    assert [a.path for a in kept2] == [other] and len(refused2) == 1


def test_no_class_rule_means_no_call_and_nothing_refused(tmp_path: Path) -> None:
    plain = "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n| never | | personal | |\n"
    root, note, other = _seeded(tmp_path, plain)
    policy = load_relevance_policy(_store_at(root))
    client = _client({})
    files = [MagicMock(path=note), MagicMock(path=other)]
    kept, refused = gate_auto_memory_classes(files, policy, client=client)
    assert kept == files and refused == []
    client.messages.create.assert_not_called()


def test_unsure_answer_keeps_the_note(tmp_path: Path) -> None:
    root, note, _other = _seeded(tmp_path, CLASS_POLICY)
    policy = load_relevance_policy(_store_at(root))
    client = _client({"commit leftover": {"category": "class:coding-workflow",
                                          "confidence": "low"}})
    kept, refused = gate_auto_memory_classes([MagicMock(path=note)], policy, client=client)
    assert len(kept) == 1 and refused == []


def test_explicit_remember_and_declared_class_skip_the_call(tmp_path: Path) -> None:
    root, note, _other = _seeded(tmp_path, CLASS_POLICY)
    policy = load_relevance_policy(_store_at(root))
    note.write_text(NOTE.replace("type: feedback", "type: feedback\nexplicit_remember: true"))
    client = _client({"commit leftover": {"category": "class:coding-workflow",
                                          "confidence": "high"}})
    kept, refused = gate_auto_memory_classes([MagicMock(path=note)], policy, client=client)
    assert len(kept) == 1 and refused == []
    client.messages.create.assert_not_called()




def test_a_later_always_rule_on_a_declared_tag_still_keeps_the_note(tmp_path: Path) -> None:
    policy_text = CLASS_POLICY + "| always | | personal | |\n"
    root, note, _other = _seeded(tmp_path, policy_text)
    policy = load_relevance_policy(_store_at(root))
    client = _client({"commit leftover": {"category": "class:coding-workflow",
                                          "confidence": "high"}})
    kept, refused = gate_auto_memory_classes([MagicMock(path=note)], policy, client=client)
    assert len(refused) == 1  # control: without the tag the note is refused
    note.write_text(NOTE.replace("type: feedback", "type: feedback\ntags: [personal]"))
    kept, refused = gate_auto_memory_classes([MagicMock(path=note)], policy, client=client)
    assert len(kept) == 1 and refused == []
