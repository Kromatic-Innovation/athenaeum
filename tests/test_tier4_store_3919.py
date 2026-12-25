"""athenaeum#3919: the pending-questions writers take the store, and keep its wikis."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import answers, storage, tiers
from athenaeum.models import EscalationItem
from tests.store_support import scratch_store

_SURFACE = (
    "storage:\n  adapters:\n    shared:\n      backing_store: markdown\n"
    "      surface_root: shared\n"
)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "shared").mkdir()
    (root / "athenaeum.yaml").write_text(_SURFACE, encoding="utf-8")
    return root


def test_the_pending_wiki_of_a_surface_is_that_location_of_the_store(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = storage.facade_for(root)
    assert tiers._pending_wiki(store, root / "shared" / "_pending_questions.md") == "shared"
    assert tiers._pending_wiki(store, root / "wiki" / "_pending_questions.md") == (
        storage.DEFAULT_ADAPTER_NAME
    )


def test_a_pending_file_outside_the_stores_wikis_is_refused(tmp_path: Path) -> None:
    store = storage.facade_for(_root(tmp_path))
    with pytest.raises(TypeError):
        tiers._pending_wiki(store, tmp_path / "elsewhere" / "_pending_questions.md")


def test_tier4_escalate_refuses_a_path_for_the_store(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with pytest.raises(TypeError):
        tiers.tier4_escalate([], root / "wiki" / "_pending_questions.md", store=root)


def test_a_correction_in_another_stores_queue_is_held(tmp_path: Path) -> None:
    store = storage.facade_for(_root(tmp_path))
    other = _root(tmp_path / "other")
    pending = other / "wiki" / "_pending_questions.md"
    block = (
        '# Pending Questions\n\n## [2026-06-01] Entity: "Correction Co" '
        "(from raw/corrections/batch.jsonl)\n- [x] Ratify?\n"
        "**Conflict type**: field-correction\n**Description**: field correction.\n\nratify\n"
    )
    pending.write_text(block, encoding="utf-8")
    report = answers.IngestAnswersReport()
    with scratch_store(other):
        assert answers.ingest_answers(pending, store, report=report) == 0
    assert report.held == 1 and report.corrections_applied == 0


def test_an_escalation_on_a_surface_leaves_the_default_wiki_alone(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = storage.facade_for(root)
    default = root / "wiki" / "_pending_questions.md"
    default.write_text("# Pending Questions\n", encoding="utf-8")
    item = EscalationItem("sessions/a.md", "Acme", "ambiguous", "Which one?")

    with scratch_store(root):
        tiers.tier4_escalate([item], root / "shared" / "_pending_questions.md", store=store)

    assert "Acme" in (root / "shared" / "_pending_questions.md").read_text(encoding="utf-8")
    assert default.read_text(encoding="utf-8") == "# Pending Questions\n"

