# SPDX-License-Identifier: Apache-2.0
"""The auto-supersession switch enacts a supersession verdict, and
``athenaeum decisions unfold`` reverses it (or a fold).

Fully offline: ``decide_supersession`` is stubbed to return an applied
decision so the test exercises the verdict-effect wiring and the real
``enact_supersession`` write, not the decision rules (``test_supersession``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import athenaeum.supersession as sup_mod
from athenaeum.cli import main
from athenaeum.comparator import VERDICT_CONTRADICTION, CompareOutcome, page_from_text
from athenaeum.decisions import list_pending_decisions
from athenaeum.models import is_tombstone, parse_frontmatter
from athenaeum.supersession import SupersessionDecision, read_supersession_records
from athenaeum.verdict_effects import apply_verdict_effect
from tests.test_unfold import _base_record, _write_fold_record, _write_live, _write_tombstone

ON = {"librarian": {"auto_supersession_enabled": True}}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("ATHENAEUM_AUTO_SUPERSESSION_ENABLED", raising=False)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path.with_name(tmp_path.name + "-cache")))


def _decision() -> SupersessionDecision:
    return SupersessionDecision(
        action=sup_mod.SUPERSESSION_APPLIED,
        winner_id="new",
        loser_id="old",
        located_passages=["the old claim"],
        conditions={},
        blocked_by=[],
        reason="newer wins",
    )


def _setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stub: bool = True
) -> tuple[Path, Path, Any, Any]:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    old_path, new_path = wiki / "old.md", wiki / "new.md"
    _write_live(old_path, name="old", body="the old claim\n")
    _write_live(new_path, name="new", body="the new claim\n")
    if stub:
        monkeypatch.setattr(sup_mod, "decide_supersession", lambda *a, **kw: _decision())
    page_old = page_from_text("old", old_path.read_text(encoding="utf-8"))
    page_new = page_from_text("new", new_path.read_text(encoding="utf-8"))
    return wiki, old_path, page_old, page_new


def _apply(store: Any, old_path: Path, page_old: Any, page_new: Any, config: Any) -> Any:
    outcome = CompareOutcome(verdict=VERDICT_CONTRADICTION, conflicting_passages=["x", "y"])
    return apply_verdict_effect(
        page_old,
        page_new,
        outcome,
        store=store,
        path_a=old_path,
        path_b=old_path.parent / "new.md",
        config=config,
    )


def _queued(store: Any) -> list[Any]:
    return list_pending_decisions(store)


class TestSwitchOn:
    def test_retires_loser_and_does_not_queue(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wiki, old_path, page_old, page_new = _setup(tmp_path, monkeypatch)
        result = _apply(store, old_path, page_old, page_new, ON)
        assert result.action == "superseded"
        assert result.details["enacted"] is True
        assert result.queued == []
        assert _queued(store) == []
        meta, _ = parse_frontmatter(old_path.read_text(encoding="utf-8"))
        assert meta["superseded_by"] == "new"
        records = read_supersession_records(store)
        assert [r["action"] for r in records] == ["applied"]

    def test_enact_failure_queues_the_verdict(
        self,
        tmp_path: Path,
        store: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        wiki, old_path, page_old, page_new = _setup(tmp_path, monkeypatch)

        def _boom(*a: Any, **kw: Any) -> Path:
            raise sup_mod.SupersessionNotEnactable("disk on fire")

        monkeypatch.setattr(sup_mod, "enact_supersession", _boom)
        result = _apply(store, old_path, page_old, page_new, ON)
        assert result.action == "queued"
        assert "disk on fire" in result.details["supersession_enact_failed"]
        assert result.queued
        assert len(_queued(store)) == 1
        assert "disk on fire" in caplog.text
        meta, _ = parse_frontmatter(old_path.read_text(encoding="utf-8"))
        assert "superseded_by" not in meta

    def test_unexpected_exception_also_queues(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wiki, old_path, page_old, page_new = _setup(tmp_path, monkeypatch)

        def _boom(*a: Any, **kw: Any) -> Path:
            raise RuntimeError("unexpected")

        monkeypatch.setattr(sup_mod, "enact_supersession", _boom)
        result = _apply(store, old_path, page_old, page_new, ON)
        assert result.action == "queued"
        assert len(_queued(store)) == 1

    def test_no_loser_path_queues(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wiki, _old_path, page_old, page_new = _setup(tmp_path, monkeypatch)
        outcome = CompareOutcome(verdict=VERDICT_CONTRADICTION, conflicting_passages=["x"])
        result = apply_verdict_effect(page_old, page_new, outcome, store=store, config=ON)
        assert result.action == "queued"
        assert len(_queued(store)) == 1


class TestLedgerAppendFailure:
    def _fail_append(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom(*a: Any, **kw: Any) -> Path:
            raise OSError("ledger disk full")

        monkeypatch.setattr(sup_mod, "append_supersession_record", _boom)

    def test_page_rolled_back_and_verdict_queued_not_flagged(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wiki, old_path, page_old, page_new = _setup(tmp_path, monkeypatch)
        before = old_path.read_bytes()
        self._fail_append(monkeypatch)
        result = _apply(store, old_path, page_old, page_new, ON)
        assert result.action == "queued"
        assert "ledger disk full" in result.details["supersession_enact_failed"]
        assert len(_queued(store)) == 1
        meta, _ = parse_frontmatter(old_path.read_text(encoding="utf-8"))
        assert "superseded_by" not in meta
        # Page content is restored, then queued and flagged contested as with the switch off.
        # Restored to its prior content; the queue path then flags it contested
        # exactly as with the switch off (that flag is the only difference).
        assert {
            k: v for k, v in meta.items() if k not in ("status", "contradictions_detected")
        } == {"name": "old"}
        assert before.split(b"---\n")[2] == old_path.read_bytes().split(b"---\n")[2]
        assert read_supersession_records(store) == []

    def test_rollback_failure_is_not_queued_and_logs_error(
        self,
        tmp_path: Path,
        store: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        wiki, old_path, page_old, page_new = _setup(tmp_path, monkeypatch)
        self._fail_append(monkeypatch)
        import athenaeum.storage as storage_mod

        original = old_path.read_bytes()
        real_view = storage_mod.dir_view

        class _View:
            def __init__(self, view: Any) -> None:
                self._v = view
                self.pages = _Pages(view.pages)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._v, name)

        class _Pages:
            def __init__(self, pages: Any) -> None:
                self._p = pages

            def __getattr__(self, name: str) -> Any:
                return getattr(self._p, name)

            def put(self, key: Any, data: bytes, **kw: Any) -> Any:
                if data == original:  # only the rollback writes the prior bytes back
                    raise OSError("rollback refused")
                return self._p.put(key, data, **kw)

        monkeypatch.setattr(storage_mod, "dir_view", lambda path: _View(real_view(path)))
        result = _apply(store, old_path, page_old, page_new, ON)
        assert result.action == "superseded"
        assert "enacted_without_ledger_record" in result.details
        assert result.queued == []
        assert _queued(store) == []
        meta, _ = parse_frontmatter(old_path.read_text(encoding="utf-8"))
        assert meta["superseded_by"] == "new"
        assert "contradictions_detected" not in meta
        assert "WITHOUT a ledger row" in caplog.text
        assert str(old_path) in caplog.text


class TestSwitchOff:
    def test_real_decision_queues_and_retires_nothing(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wiki, old_path, page_old, page_new = _setup(tmp_path, monkeypatch, stub=False)
        before = old_path.read_text(encoding="utf-8")
        result = _apply(store, old_path, page_old, page_new, None)
        assert result.action == "queued"
        assert len(_queued(store)) == 1
        meta, _ = parse_frontmatter(old_path.read_text(encoding="utf-8"))
        assert "superseded_by" not in meta
        assert before.split("---")[2] == old_path.read_text(encoding="utf-8").split("---")[2]
        assert read_supersession_records(store) == []

    def test_applied_decision_is_recorded_not_enacted(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wiki, old_path, page_old, page_new = _setup(tmp_path, monkeypatch)
        result = _apply(store, old_path, page_old, page_new, None)
        assert result.action == "superseded"
        assert "enacted" not in result.details
        meta, _ = parse_frontmatter(old_path.read_text(encoding="utf-8"))
        assert "superseded_by" not in meta
        assert read_supersession_records(store) == []


class TestUnfoldCommand:
    def _run(self, tmp_path: Path, capsys: Any, *extra: str) -> tuple[int, str]:
        rc = main(["decisions", "unfold", *extra, "--path", str(tmp_path), "--json"])
        return rc, capsys.readouterr().out

    def test_restores_superseded_page(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        wiki, old_path, page_old, page_new = _setup(tmp_path, monkeypatch)
        _apply(store, old_path, page_old, page_new, ON)
        retired = old_path.read_text(encoding="utf-8")

        rc, out = self._run(tmp_path, capsys, "old")
        assert rc == 0
        assert json.loads(out)["applied"] is False
        assert old_path.read_text(encoding="utf-8") == retired  # dry-run: unchanged

        rc, out = self._run(tmp_path, capsys, "old", "--apply")
        assert rc == 0
        assert json.loads(out)["action"] == "restored"
        meta, body = parse_frontmatter(old_path.read_text(encoding="utf-8"))
        assert meta == {"name": "old"}
        assert body == "the old claim\n"
        assert [r["action"] for r in read_supersession_records(store)] == ["applied", "reversed"]

    def test_restores_folded_page(self, tmp_path: Path, capsys: Any) -> None:
        from athenaeum.content_hashing import content_hash

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        canonical = wiki / "canonical.md"
        source = wiki / "source.md"
        _write_live(canonical, name="Canonical", body="canonical body\n")
        _write_tombstone(source, name="Source", folded_into="canonical")
        _write_fold_record(
            wiki,
            _base_record(
                folded_sources=["source.md"],
                aliases_added=[],
                links_rewritten=[],
                canonical_content_hash=content_hash(canonical.read_text(encoding="utf-8")),
                coordinates_widened={},
            ),
        )
        folded = source.read_text(encoding="utf-8")

        rc, out = self._run(tmp_path, capsys, "source")
        assert rc == 0 and json.loads(out)["applied"] is False
        assert source.read_text(encoding="utf-8") == folded

        rc, out = self._run(tmp_path, capsys, "source", "--apply")
        assert rc == 0 and json.loads(out)["action"] == "direct"
        meta, _ = parse_frontmatter(source.read_text(encoding="utf-8"))
        assert not is_tombstone(meta)

    def test_live_page_is_refused(self, tmp_path: Path, capsys: Any) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        _write_live(wiki / "plain.md", name="plain", body="x\n")
        rc, _out = self._run(tmp_path, capsys, "plain", "--apply")
        assert rc == 2
