# SPDX-License-Identifier: Apache-2.0
"""The act gates and the off-corpus guard read the knowledge root they read before (athenaeum#3919).

Slice 30 of the store-reference rename hands these call sites a store where they used to
hand the knowledge-root path:

- ``decisions answer`` gives ``access.acts.authorize`` the store it opened over the root;
- the MCP server's act gate (``_act_refusal``) gives it the server's own store;
- ``retire_targets`` gives ``off_corpus_root`` / ``erase_off_corpus_record`` the store of
  the knowledge root it plans against.

A store over a bare wiki or raw folder names that folder as ``directory()``, so a gate
handed such a store would read a different ``athenaeum.yaml``. These tests pin that each
store handed on here names the knowledge root itself, and that an unreadable
``athenaeum.yaml`` at that root still refuses the act.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, storage
from athenaeum.cli import main
from athenaeum.storage import facade_for
from tests.test_decision_answers import _write_question_block


def _record_authorize(monkeypatch: pytest.MonkeyPatch) -> list[Path | None]:
    """Wrap ``access.acts.authorize`` to record the directory of each store it is given."""
    seen: list[Path | None] = []
    real = access.acts.authorize

    def _recording(*args: Any, **kwargs: Any) -> Any:
        store = kwargs.get("store")
        seen.append(None if store is None else store.directory())
        return real(*args, **kwargs)

    monkeypatch.setattr(access.acts, "authorize", _recording)
    return seen


def _answer_argv(root: Path, qid: str) -> list[str]:
    return [
        "decisions", "answer", "--path", str(root), "--id", qid, "--type", "question",
        "--answer", json.dumps({"verdict": "Series B."}), "--json",
    ]  # fmt: skip


def test_decisions_answer_gate_reads_the_knowledge_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "wiki").mkdir()
    (tmp_path / "raw").mkdir()
    qid = _write_question_block(tmp_path / "wiki" / "_pending_questions.md")
    seen = _record_authorize(monkeypatch)

    assert main(_answer_argv(tmp_path, qid)) == 0

    assert seen == [tmp_path]


def test_decisions_answer_refuses_on_an_unreadable_root_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "wiki").mkdir()
    (tmp_path / "raw").mkdir()
    qid = _write_question_block(tmp_path / "wiki" / "_pending_questions.md")
    (tmp_path / "athenaeum.yaml").write_text("- not\n- a mapping\n", encoding="utf-8")

    assert main(_answer_argv(tmp_path, qid)) != 0

    assert json.loads(capsys.readouterr().err)["error_code"] == "forbidden"
    assert "athenaeum.yaml is not a mapping" in caplog.text
    assert not list((tmp_path / "raw").glob("answers/*"))


def test_mcp_act_gate_reads_the_knowledge_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    raw = tmp_path / "raw"
    wiki = tmp_path / "wiki"
    raw.mkdir()
    wiki.mkdir()
    server = create_server(facade_for(wiki.parent), cache_dir=tmp_path / "cache")
    seen = _record_authorize(monkeypatch)

    async def _call() -> Any:
        tool = await server.get_tool("resolve_question")
        return tool.fn("no-such-id", "an answer body")

    asyncio.run(_call())

    assert seen == [tmp_path]


def test_retire_plan_off_corpus_root_is_the_knowledge_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: storage.StorageFacade
) -> None:
    from athenaeum import retire_targets

    seen: list[Path] = []

    def _recording(config: Any, store: storage.StorageFacade) -> None:
        seen.append(store.directory())
        return None

    monkeypatch.setattr(retire_targets, "off_corpus_root", _recording)
    (tmp_path / "wiki").mkdir()
    (tmp_path / "raw").mkdir()

    retire_targets.plan_retirement(store, ["no-such-uid"], None)

    assert seen == [tmp_path]
