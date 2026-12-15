# SPDX-License-Identifier: Apache-2.0
"""The librarian's attribution-escalation and intake-audit phases run under an open
store (athenaeum#3646).

Each test seeds a knowledge root that no store has ever been opened on in this process
(a facade once opened would be revived and bind the writes anyway, athenaeum#3513),
then runs the phase with the unbound-write refusal switched on. A write the phase
made outside an open store would be refused; the attribution phase turns any failure
into ``skipped_failed``, so the filed and queued counts are what pin the binding.
"""

from __future__ import annotations

import gc
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import librarian, pii_attribution, storage
from athenaeum.storage import wiki_dir
from tests.test_attribution_escalation import (
    _TARGET_NAME,
    _TARGET_UID,
    _VALUE,
    EXCLUDED_CONFIG,
    FakeLLMClient,
    _entry,
    _patch_record,
    _suspect_verdict,
    _write_contact_record,
    _write_page,
)
from tests.test_librarian_run_phases import _make_ctx


def _store_marked_root(tmp_path: Path) -> Path:
    """A knowledge root marked by its ``athenaeum.yaml``, with no store opened on it."""
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    (knowledge / "raw").mkdir()
    (knowledge / "athenaeum.yaml").write_text("storage: {history: none}\n")
    return knowledge


@pytest.mark.parametrize("refuse", [False, True])
def test_attribution_phase_files_and_queues_under_an_open_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refuse: bool
) -> None:
    _patch_record(monkeypatch, _entry(threshold=0.90))
    knowledge = _store_marked_root(tmp_path)
    with storage.acting_as(storage.Caller.system("librarian")):
        _write_page(knowledge / "wiki", uid=_TARGET_UID, name=_TARGET_NAME)
        context = pii_attribution.build_attribution_context(knowledge, EXCLUDED_CONFIG)
        _write_contact_record(
            context.contacts_root, "target.md", uid=_TARGET_UID, emails=["old@example.com"]
        )
        for value in (_VALUE, "below@example.org"):
            pii_attribution.park_suspect(
                context,
                value,
                _suspect_verdict(context, value=value),
                target_uid=_TARGET_UID,
                target_name=_TARGET_NAME,
                writer=pii_attribution.WRITER_OBSERVED_CONTACT,
                source_ref="raw/intake/x.md",
                shadow=False,
            )
    del context
    gc.collect()
    monkeypatch.setattr(wiki_dir, "_REFUSE_UNBOUND_STORE_WRITES", refuse)

    def _responder(**kwargs: Any) -> str:
        content = str((kwargs.get("messages") or [{}])[0].get("content", ""))
        if _VALUE in content:
            return json.dumps({"verdict": "own", "score": 0.95})
        return json.dumps({"verdict": "other-unknown", "score": 0.10})

    monkeypatch.setattr(
        librarian, "build_llm_client", lambda *a, **k: FakeLLMClient(responder=_responder)
    )
    ctx = _make_ctx(tmp_path, knowledge_root=knowledge)
    ctx.config = {**EXCLUDED_CONFIG, "librarian": {"attribution": {"escalate": True}}}
    with storage.acting_as(storage.Caller.system("librarian")):
        librarian._run_attribution_shadow_phase(ctx)

    summary = ctx.attribution_shadow_summary
    assert summary is not None and not summary.get("skipped_failed"), summary
    assert summary["enforced_filed"] == 1
    assert summary["enforced_queued"] == 1
    assert (knowledge / "wiki" / "_pending_questions.md").is_file()


@pytest.mark.parametrize("refuse", [False, True])
def test_intake_audit_phase_raises_its_question_under_an_open_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refuse: bool
) -> None:
    knowledge = _store_marked_root(tmp_path)
    (knowledge / "raw" / "daily-activity").mkdir()
    (knowledge / "raw" / "daily-activity" / "events.bak").write_text("{}\n")
    monkeypatch.setattr(wiki_dir, "_REFUSE_UNBOUND_STORE_WRITES", refuse)
    ctx = _make_ctx(tmp_path, knowledge_root=knowledge)
    with storage.acting_as(storage.Caller.system("librarian")):
        librarian._run_intake_audit_phase(ctx)

    assert ctx.intake_audit_summary is not None
    assert ctx.intake_audit_summary["raised_groups"] == 1
    assert "unmatched extension" in (knowledge / "wiki" / "_pending_questions.md").read_text()


def test_a_dry_run_of_either_phase_opens_no_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import store_decisions

    opened: list[Path] = []
    monkeypatch.setattr(
        store_decisions, "open_store_scope", lambda root, config=None: opened.append(root)
    )
    knowledge = _store_marked_root(tmp_path)
    ctx = _make_ctx(tmp_path, knowledge_root=knowledge, dry_run=True)
    ctx.config = {**EXCLUDED_CONFIG, "librarian": {"attribution": {"escalate": True}}}
    monkeypatch.setattr(librarian, "build_llm_client", lambda *a, **k: FakeLLMClient())
    librarian._run_intake_audit_phase(ctx)
    librarian._run_attribution_shadow_phase(ctx)
    assert opened == []
