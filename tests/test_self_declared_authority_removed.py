# SPDX-License-Identifier: Apache-2.0
"""Self-declared identity confers no authority, and there is no switch for it (athenaeum#3305).

Before athenaeum#3305 a ``librarian.writer_identity_enforced`` flag (default off)
decided whether a memory's own ``asserter`` grants ranked one writer above another
and whether an ``ingest-answers`` answer was recorded as ``human`` or
``human-unverified``. The flag, the grant ranking and the grant-implication map
are gone. What stays, and is pinned here:

* an answer recorded by ``ingest-answers`` is ``resolved_by="human"`` (the old
  default), and a re-surfaced fingerprint is then auto-applied as before;
* the settings that used to switch this on change nothing in the library
  (the commands refuse them: ``tests/test_removed_access_settings.py``);
* a supersession between two asserters is decided without any grants ranking
  (``tests/test_supersession.py::TestSelfDeclaredGrantsConferNoAuthority``).
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from athenaeum.answer_ingest import ingest_answers
from athenaeum.fingerprint import claim_pair_fingerprint, load_resolved_records, record_resolution
from athenaeum.models import EscalationItem
from athenaeum.tiers import tier4_escalate
from tests.store_support import queue_store, scratch_store

CLAIM_A = "Acme is headquartered in Boston."
CLAIM_B = "Acme is headquartered in Austin."

#: The settings that used to turn the flag on. Neither is read any more.
OLD_FLAG_CONFIG: dict[str, Any] = {"librarian": {"writer_identity_enforced": True}}


def _store(root: Path) -> Any:
    """The store of the knowledge root *root* (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


def _knowledge_root(tmp_path: Path) -> Path:
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "raw").mkdir(parents=True, exist_ok=True)
    return tmp_path


def _desc(p1: str, p2: str, members: tuple[str, str] | None = None) -> str:
    parts = ["Rationale text.", f"Passage 1: {p1}", f"Passage 2: {p2}"]
    if members:
        parts.append(f"Members involved: {members[0]}, {members[1]}")
    return "\n".join(parts)


class _PinnedDate(date):
    """``date`` whose ``today()`` is fixed, so the question header date is stable."""

    @classmethod
    def today(cls) -> date:  # type: ignore[override]
        return date(2026, 1, 1)


def _answer_through_ingest(root: Path, config: dict[str, Any] | None) -> None:
    """Escalate CLAIM_A/CLAIM_B on a first page, answer it, run ingest-answers."""
    pending = root / "wiki" / "_pending_questions.md"
    (root / "raw" / "wiki").mkdir(parents=True, exist_ok=True)
    (root / "raw" / "wiki" / "x.md").write_text("Acme notes.\n", encoding="utf-8")
    with mock.patch("athenaeum.tiers.date", _PinnedDate):
        tier4_escalate(
            [
                EscalationItem(
                    raw_ref="wiki/x.md",
                    entity_name="Acme",
                    conflict_type="factual",
                    description=_desc(CLAIM_A, CLAIM_B),
                )
            ],
            pending, store=queue_store(pending),
        )
    text = pending.read_text().replace("- [ ]", "- [x]", 1) + "\nnot_a_conflict Both are fine.\n"
    pending.write_text(text, encoding="utf-8")
    ingest_answers(pending, _store(root), config=config)


def _resurfaced(root: Path) -> int:
    """Re-surface the same claim pair on another page; return the suppressed count."""
    item = EscalationItem(
        raw_ref="wiki/y.md",
        entity_name="AcmeOnPageY",
        conflict_type="factual",
        description=_desc(CLAIM_A, CLAIM_B, ("pageY/c.md", "pageY/d.md")),
    )
    return tier4_escalate(
        [item],
        root / "wiki" / "_pending_questions.md",
        store=queue_store(root / "wiki" / "_pending_questions.md"),
    )


def _ingest_records(root: Path) -> list[dict[str, Any]]:
    cache = root / "raw" / "_resolved_contradictions.jsonl"
    return [json.loads(ln) for ln in cache.read_text().splitlines() if ln.strip()]


class TestEscalationAnswerIsRecordedAsHuman:
    def test_ingest_records_the_answer_as_human(self, tmp_path: Path) -> None:
        root = _knowledge_root(tmp_path)
        _answer_through_ingest(root, None)
        rows = _ingest_records(root)
        assert [r["resolved_by"] for r in rows] == ["human"]
        assert rows[0]["action"] == "not_a_conflict"
        archive = root / "wiki" / "_pending_questions_archive.md"
        assert archive.exists() and "Both are fine." in archive.read_text()

    def test_resurfaced_fingerprint_auto_applies(self, tmp_path: Path) -> None:
        root = _knowledge_root(tmp_path)
        _answer_through_ingest(root, None)
        assert _resurfaced(root) == 1
        assert "AcmeOnPageY" not in (root / "wiki" / "_pending_questions.md").read_text()

    @pytest.mark.parametrize("via", ["config", "env"])
    def test_the_old_flag_changes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via: str
    ) -> None:
        """The library no longer reads the flag; the commands refuse it before this runs."""
        root = _knowledge_root(tmp_path)
        if via == "env":
            monkeypatch.setenv("ATHENAEUM_WRITER_IDENTITY_ENFORCED", "1")
        _answer_through_ingest(root, OLD_FLAG_CONFIG if via == "config" else None)
        assert [r["resolved_by"] for r in _ingest_records(root)] == ["human"]
        assert _resurfaced(root) == 1

    def test_an_older_unverified_record_is_still_not_human(self, tmp_path: Path) -> None:
        """A record an older release wrote as ``human-unverified`` is not auto-applied."""
        root = _knowledge_root(tmp_path)
        fp = claim_pair_fingerprint(CLAIM_A, CLAIM_B, "factual")
        with scratch_store(root) as opened:
            record_resolution(
                opened, fingerprint=fp, verdict="not_a_conflict", resolved_by="human-unverified"
            )
            assert load_resolved_records(opened)[fp]["resolved_by"] == "human-unverified"
        assert _resurfaced(root) == 0
        assert "AcmeOnPageY" in (root / "wiki" / "_pending_questions.md").read_text()
