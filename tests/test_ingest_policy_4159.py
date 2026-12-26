# SPDX-License-Identifier: Apache-2.0
"""What ``ingest`` sets aside, through the real ``run`` with a mock model (athenaeum#4159).

A file left out by config or policy is never stamped: it is compiled by the
first ingest after the setting changes. Only a file no setting could make
claimable is stamped.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

import athenaeum.librarian as librarian
from athenaeum.cli import main
from athenaeum.librarian import ingest
from athenaeum.merge import RunDeadlineExceeded
from athenaeum.relevance_policy import POLICY_FILENAME
from tests.test_ingest_reindex import _seed_knowledge_root

_NOTE = "---\nname: {name}\ntype: feedback\noriginSessionId: s1\n{extra}---\n{body}\n"


def _note(name: str, extra: str = "", body: str = "Always do it.") -> str:
    return _NOTE.format(name=name, extra=extra, body=body)


def _put(root: Path, rel: str, text: str = "a note\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _model(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    answer = client.messages.create.return_value
    answer.content = [SimpleNamespace(type="text", text="{}")]
    answer.usage = SimpleNamespace(
        input_tokens=1,
        output_tokens=1,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )
    answer.stop_reason = "end_turn"
    monkeypatch.setattr("anthropic.Anthropic", lambda **_k: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    return client


def _ingest(root: Path, tmp_path: Path, **kwargs: Any) -> Any:
    kwargs.setdefault("retire", False)
    return ingest(
        raw_store=root / "raw",
        wiki_store=root / "wiki",
        store=root,
        cache_dir=tmp_path / "cache",
        **kwargs,
    )


def _manifest(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "cache" / "ingest-manifest.json").read_text())


# Each setting returns (the note's frontmatter lines, scope, exclude, lift).
def _ephemeral(root: Path) -> tuple[str, str, Any, Any]:
    config = root / "athenaeum.yaml"

    def _set(pattern: str) -> Any:
        return lambda: config.write_text(
            yaml.safe_dump({"librarian": {"ephemeral_scopes": [pattern]}})
        )

    return "", "my-tmpscope-x", _set("*tmpscope*"), _set("*nothing-matches*")


def _never_ingest(root: Path) -> tuple[str, str, Any, Any]:
    manifest = root / "authority-manifest.yaml"
    body = {
        "version": 1,
        "sources": [
            {
                "slug": "css",
                "location": "a.css",
                "kind": "config",
                "topics": ["webfont-embedding"],
            }
        ],
    }

    def _set(classes: list[str]) -> Any:
        return lambda: manifest.write_text(
            yaml.safe_dump({**body, "never_ingest_classes": classes})
        )

    return (
        "topics: [webfont-embedding]\n",
        "scope",
        _set(["mirror-of-live-source"]),
        _set([]),
    )


def _relevance(root: Path) -> tuple[str, str, Any, Any]:
    policy = root / "wiki" / "_schema" / POLICY_FILENAME
    (root / "wiki" / "_schema" / "tags.md").write_text(
        "# Tags\n\n| Tag |\n|-----|\n| active |\n| personal |\n"
    )
    return (
        "tags: [personal]\n",
        "scope",
        lambda: policy.write_text(
            "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n| never | | personal | |\n"
        ),
        policy.unlink,
    )


@pytest.mark.parametrize("setting", [_ephemeral, _never_ingest, _relevance])
def test_a_file_the_policy_leaves_out_compiles_once_the_policy_changes(
    tmp_path: Path, setting: Any
) -> None:
    root = _seed_knowledge_root(tmp_path)
    extra, scope, exclude, lift = setting(root)
    exclude()
    rel = f"raw/auto-memory/{scope}/feedback_keep.md"
    _put(root, rel, _note("keep", extra, "EPHMARK always do the thing"))
    _put(root, "raw/auto-memory/scope/feedback_ok.md", _note("ok"))

    first = _ingest(root, tmp_path)
    assert first.set_aside == {"policy-excluded": 1}
    assert rel not in _manifest(tmp_path)["hashes"]
    assert _ingest(root, tmp_path).noop  # not re-run while the setting stands

    lift()
    after = _ingest(root, tmp_path)
    assert not after.noop and after.new_or_changed == 1 and after.set_aside is None
    assert rel in _manifest(tmp_path)["hashes"]
    assert "set_aside" not in _manifest(tmp_path)  # the row is cleared


@pytest.mark.parametrize("how", ["ephemeral-only", "nothing-claimed"])
def test_when_no_auto_memory_file_is_claimed_the_next_tick_is_a_no_op(
    tmp_path: Path, how: str
) -> None:
    """Both early returns: everything filtered, and discovery finding nothing."""
    root = _seed_knowledge_root(tmp_path)
    if how == "ephemeral-only":
        _, scope, exclude, _lift = _ephemeral(root)
        exclude()
        _put(root, f"raw/auto-memory/{scope}/feedback_x.md", _note("x"))
        expected = {"policy-excluded": 1}
    else:
        _put(root, "raw/auto-memory/scope/untyped.md")
        expected = {"not-auto-memory": 1}

    assert _ingest(root, tmp_path).set_aside == expected
    second = _ingest(root, tmp_path)
    assert second.noop and second.set_aside == expected


def test_a_symlinked_knowledge_root_reports_compiled_files_as_compiled(tmp_path: Path) -> None:
    root = _seed_knowledge_root(tmp_path)
    _put(root, "raw/auto-memory/scope/feedback_ok.md", _note("ok"))
    link = tmp_path / "link"
    link.symlink_to(root)

    first = _ingest(link, tmp_path)

    assert first.set_aside is None and first.waiting is None
    assert _ingest(link, tmp_path).noop


def test_each_file_of_a_mixed_backlog_is_counted_once(tmp_path: Path) -> None:
    root = _seed_knowledge_root(tmp_path)
    for rel in (
        "raw/auto-memory/scope/feedback_ok.md",  # compiled, stays on disk
        "raw/auto-memory/scope/untyped.md",  # not-auto-memory
        "raw/loose.md",  # no-source-directory
        "raw/_stores/st_b6t3kd5wq2mx/inbox.md",  # deferred, stays waiting
    ):
        _put(root, rel, _note("ok") if rel.endswith("_ok.md") else "not a message\n")

    result = _ingest(root, tmp_path)

    assert result.waiting == {"store-intake": 1}
    assert sum(result.set_aside.values()) == 2
    assert result.new_or_changed + sum(result.set_aside.values()) == 4


def test_the_phase_reports_nothing_when_it_stops_at_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _seed_knowledge_root(tmp_path)
    _put(root, "raw/auto-memory/scope/feedback_ok.md", _note("ok"))

    def _stop(*_a: Any, **_k: Any) -> Any:
        raise RunDeadlineExceeded("merge")

    monkeypatch.setattr(librarian, "_compile_auto_memory", _stop)
    result = _ingest(root, tmp_path)

    assert result.exit_code == librarian.EXIT_GRACEFUL_PARTIAL
    assert result.waiting == {"auto-memory": 1}
    assert _ingest(root, tmp_path).new_or_changed == 1


def test_a_failed_run_stamps_and_reports_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = _seed_knowledge_root(tmp_path)
    _put(root, "raw/loose.md")
    _put(root, "raw/auto-memory/scope/untyped.md")

    def _fail(*args: object, **kwargs: Any) -> int:
        kwargs["out_run_stats"]["auto_memory_compiled"] = {}
        return 1

    monkeypatch.setattr(librarian, "run", _fail)
    with caplog.at_level(logging.WARNING):
        result = _ingest(root, tmp_path)

    assert result.set_aside is None and "ingest-set-aside" not in caplog.text
    assert not (tmp_path / "cache" / "ingest-manifest.json").exists()


@pytest.mark.parametrize("rel", ["raw/sessions/sub/note.md", "raw/sessions/held.md"])
def test_waiting_entity_files_are_not_set_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rel: str
) -> None:
    """One level of nesting is in reach; a file in backoff will be retried."""
    from athenaeum import stuck_ledger
    from athenaeum.storage import facade_for

    root = _seed_knowledge_root(tmp_path)
    note = _put(root, rel)
    if rel.endswith("held.md"):
        raw = SimpleNamespace(content=note.read_text())
        entry = {"hash": stuck_ledger.stuck_content_hash(raw), "failures": 1}
        stuck_ledger.write_stuck_ledger(facade_for(root), {"sessions/held.md": entry})
    monkeypatch.setattr(librarian, "run", lambda *a, **_k: 0)

    result = _ingest(root, tmp_path)

    assert result.set_aside is None and result.waiting == {"entity": 1}


def test_set_aside_names_are_capped_in_the_log_and_listed_by_status_and_doctor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from athenaeum.doctor import check_ingest_set_aside

    root = _seed_knowledge_root(tmp_path)
    for i in range(25):
        _put(root, f"raw/a/b/c/note-{i:02d}.md")
    monkeypatch.setattr(librarian, "run", lambda *a, **_k: 0)
    with caplog.at_level(logging.WARNING):
        _ingest(root, tmp_path)

    (line,) = [m for m in caplog.messages if m.startswith("ingest-set-aside")]
    assert "count=25" in line and "(+15 more)" in line and "note-11" not in line
    assert len(_manifest(tmp_path)["set_aside"]) == 25
    cache = tmp_path / "cache"
    assert "nested-too-deep=25" in check_ingest_set_aside(cache).detail
    capsys.readouterr()
    assert main(["status", "--path", str(root), "--cache-dir", str(cache)]) == 0
    assert "Raw files set aside by ingest: nested-too-deep=25" in capsys.readouterr().out
