"""athenaeum#3919: the pending-questions writers take the store, and keep its wikis."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import answers, resolutions, storage, tiers
from athenaeum.fingerprint import (
    find_resolved_record,
    fingerprint_from_description,
    record_resolution,
)
from athenaeum.models import EscalationItem
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.resolutions import ResolutionProposal
from tests import test_answers
from tests import test_reresolve_open_questions as reresolve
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


_RECEIPTS = {"librarian": {"transcript_receipts_enabled": True}}


def _spy_locations(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Record the location each gate reads the wiki at."""
    seen: dict[str, list[str]] = {"threshold": [], "correct": []}

    def threshold(*args: object, **kwargs: object) -> None:
        seen["threshold"].append(kwargs["location"])

    def correct(*args: object, **kwargs: object) -> tuple[bool, str]:
        seen["correct"].append(kwargs["location"])
        return False, "no-transcript"

    monkeypatch.setattr(resolutions, "resolve_auto_apply_threshold_for", threshold)
    monkeypatch.setattr(resolutions, "_transcript_authorizes_correct", correct)
    return seen


@pytest.mark.parametrize("action, gate", [("keep_a", "threshold"), ("correct_a", "correct")])
def test_the_auto_apply_gates_read_the_surface(
    action: str, gate: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    store = storage.facade_for(root)
    seen = _spy_locations(monkeypatch)
    proposal = ResolutionProposal("a", action, "why", 0.99)
    item = EscalationItem("sessions/a.md", "Acme", "factual", "Which?", proposal=proposal)

    with scratch_store(root):
        tiers.tier4_escalate(
            [item], root / "shared" / "_pending_questions.md", store=store, config=_RECEIPTS
        )

    assert seen[gate] and set(seen[gate]) == {"shared"}, seen


@pytest.mark.parametrize("action, gate", [("keep_a", "threshold"), ("correct_a", "correct")])
def test_the_reresolve_gates_read_the_surface(
    action: str, gate: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    made = reresolve._escalate_proposalless(root)
    pending = root / "shared" / "_pending_questions.md"
    made.rename(pending)
    store = storage.facade_for(root)
    seen = _spy_locations(monkeypatch)
    client = reresolve._fake_client(reresolve._payload(action, confidence=0.99))

    with scratch_store(root):
        tiers.reresolve_open_questions(pending, store=store, client=client, config=_RECEIPTS)

    assert seen[gate] and set(seen[gate]) == {"shared"}, seen
    assert not made.exists()


def _ratified_correction(wiki: Path) -> tuple[Path, Path]:
    """A page in *wiki*'s store and a ratified correction to it, as block text."""
    meta = {"uid": "person-a", "type": "person", "name": "A", "current_title": "CTO"}
    page = test_answers.TestFieldCorrectionApply._write_page(wiki, "person-a.md", meta)
    block, _ = test_answers.TestFieldCorrectionApply._correction_block(
        entity="A", target={"uid": "person-a"}, op="set", field="current_title",
        value="VP", checkbox="[x]", answer="ratify",
    )
    return page, "# Pending Questions\n\n" + block


@pytest.mark.parametrize("owned", [True, False])
def test_a_correction_applies_only_from_a_folder_the_store_owns(
    owned: bool, tmp_path: Path
) -> None:
    root = _root(tmp_path)
    page, text = _ratified_correction(root / "wiki")
    folder = root / ("wiki" if owned else "elsewhere")
    folder.mkdir(exist_ok=True)
    pending = folder / "_pending_questions.md"
    pending.write_text(text, encoding="utf-8")
    before = page.read_bytes()
    fields = {"current_title": {"shape": "scalar", "writers": []}}
    report = answers.IngestAnswersReport()

    with acting_as(RequestContext.system("cli")):
        answers.ingest_answers(
            pending,
            storage.facade_for(root),
            report=report,
            config={"librarian": {"corrections": {"fields": fields}}},
        )

    assert (page.read_bytes() != before) is owned, report
    assert report.held == (0 if owned else 1), report
