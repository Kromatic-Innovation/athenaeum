# SPDX-License-Identifier: Apache-2.0
"""Text added to a raw note while it is compiled is not deleted with the note."""

from __future__ import annotations

from pathlib import Path

import anthropic
import pytest

from athenaeum import batch as batch_module
from athenaeum import compile_file
from athenaeum.librarian import run
from athenaeum.models import ProcessingResult
from athenaeum.relevance_policy import RelevanceDrop, RelevanceGateResult
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _scripted_responder,
    _seed_root,
    _store_over,
)
from tests.test_librarian_deadline import _seed_knowledge_root


@pytest.mark.parametrize("action", ["", "quarantine", "delete"], ids=["compiled", "moved", "drop"])
def test_a_note_added_to_while_compiled_is_kept_for_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    root = _seed_knowledge_root(tmp_path, n_files=2)
    if action:  # nothing is made of either note, so both are drops
        (root / "athenaeum.yaml").write_text(f"librarian:\n  drop_action: {action}\n")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    edited, plain = sorted((root / "raw/sessions").glob("*.md"))
    seen: list[str] = []

    def compile_one(raw, *args, **kwargs):
        seen.append(raw.content)
        if raw.path.name == edited.name and "LATE" not in raw.content:
            raw.path.write_text(raw.content + "LATE\n", encoding="utf-8")
        return ProcessingResult(raw_file=raw, handled_no_op=not action)

    monkeypatch.setattr("athenaeum.librarian.process_one", compile_one)

    run(_store_over(root), max_api_calls=100, max_runtime=0)
    assert edited.exists() and not plain.exists()
    assert not any("LATE" in text for text in seen)
    drops = root / "wiki/_drops.jsonl"
    if action:  # only the note that is gone is recorded as dropped
        assert plain.name in drops.read_text() and edited.name not in drops.read_text()

    run(_store_over(root), max_api_calls=100, max_runtime=0)
    assert "LATE" in seen[-1]
    assert not edited.exists()


def test_a_batch_compile_keeps_a_note_added_to_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contents = [
        "Standalone fact about WidgetAlpha gadget.\n",
        "Acme Corp shipped a product.\n",
        "Nothing here makes a page.\n",
    ]
    root = _seed_root(tmp_path, "batch", contents, with_acme=True)
    edited = sorted((root / "raw/sessions").glob("*.md"))
    _clean_env(monkeypatch)

    def respond(params):
        for path in edited:
            if "LATE" not in path.read_text(encoding="utf-8"):
                path.write_text(path.read_text(encoding="utf-8") + "LATE\n", encoding="utf-8")
        return _scripted_responder(params)

    client = _FakeClient(respond, allow_sync=False)
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: client)

    assert run(_store_over(root), batch_mode=True) == 0

    assert client.batches.submitted
    assert all("LATE" in path.read_text(encoding="utf-8") for path in edited)


CLAIM = "Acme Corp shipped a product. Human-confirmed (Pat, 2026-07-02).\n"


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("dropped", [False, True], ids=["claim", "part dropped"])
def test_a_note_only_the_compile_changed_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, dropped: bool
) -> None:
    root = _seed_root(tmp_path, "k", [CLAIM + "\nA second item.\n"], with_acme=True)
    _clean_env(monkeypatch)
    if dropped:

        def gate(policy, content, **kwargs):
            drop = RelevanceDrop(None, 1, "A second item.", discard_rule="r")
            kept = content.replace("A second item.\n", "")
            return RelevanceGateResult(drops=(drop,), kept_content=kept, n_items=2)

        for module in (compile_file, batch_module):
            monkeypatch.setattr(module, "gate_raw_content", gate)
            monkeypatch.setattr(module, "discarded_page_types", lambda config: {"x"})
    client = _FakeClient(_scripted_responder, allow_sync=not batch)
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: client)

    assert run(_store_over(root), batch_mode=batch) == 0

    assert not list((root / "raw/sessions").glob("*.md"))
