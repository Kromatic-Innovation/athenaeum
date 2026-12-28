# SPDX-License-Identifier: Apache-2.0
"""A removed config key must not stop an unattended compile (athenaeum#3460).

``librarian.corrections.sensitive_fields`` used to make every triggered compile
exit 1 (``RemovedCorrectionsConfigError``) until someone read the logs. The
compile now SKIPS the correction phase for that run (batches stay queued),
warns once with the replacement text, and carries on. The same holds for an
unknown top-level key, which is warned about once and never raises.
Interactive surfaces keep their refusal (see ``test_corrections_route_by_storage``).
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum.cli import main as cli_main
from athenaeum.config_core import parse_config
from athenaeum.librarian import run
from athenaeum.storage import facade_for
from tests.store_support import wiki_index
from tests.test_session_end import _write_tier0_raw

BATCH_NAME = "20260806T140211Z-9f3ac1d2.jsonl"


@pytest.fixture(autouse=True)
def _mock_anthropic(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    import anthropic as anthropic_mod

    client = MagicMock()
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    monkeypatch.setenv("ATHENAEUM_LLM_PROVIDER", "api")
    return client


def _root(tmp_path: Path, extra_yaml: str) -> Path:
    root = tmp_path / "kb"
    assert cli_main(["init", "--path", str(root), "--no-history"]) == 0
    cfg = root / "athenaeum.yaml"
    cfg.write_text(cfg.read_text() + "\n" + extra_yaml, encoding="utf-8")
    return root


def _queue_correction_batch(root: Path) -> Path:
    src = root / "raw" / "delivery-monitor"
    src.mkdir(parents=True)
    envelope = (
        '{"record": "batch", "schema_version": 1, "submitter": "delivery-monitor", '
        '"batch_id": "20260806T140211Z-9f3ac1d2", "created_at": "2026-08-06T14:02:11Z", '
        '"defaults": {}}'
    )
    rec = (
        '{"record": "correction", "target": {"uid": "p-0001"}, "op": "set", '
        '"field": "bounced", "value": "2026-08-06", '
        '"source": "api:delivery-monitor:2026-08-06", "observed_at": "2026-08-06T14:01:55Z"}'
    )
    batch = src / BATCH_NAME
    batch.write_text(envelope + "\n" + rec + "\n")
    return batch


def _run(root: Path) -> int:
    return run(facade_for(root))


_REMOVED_KEY_YAML = (
    "librarian:\n"
    "  corrections:\n"
    "    fields:\n"
    "      bounced:\n"
    "        shape: scalar\n"
    "        writers: [delivery-monitor]\n"
    "    sensitive_fields:\n"
    "      emails: pii\n"
)


def test_compile_with_removed_sensitive_fields_key_exits_zero_and_skips_corrections(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path, _REMOVED_KEY_YAML)
    batch = _queue_correction_batch(root)
    before = batch.read_bytes()
    _write_tier0_raw(root, "p-0001", "Alice Example", "20260101T000000Z", "aaaa0001")

    with caplog.at_level(logging.WARNING):
        rc = _run(root)

    # The rest of the compile ran: the page is written and the run exits 0.
    assert rc == 0
    assert list((root / "wiki").glob("p-0001-*.md"))
    # The correction phase was skipped, not applied: the batch is untouched and queued.
    assert batch.read_bytes() == before
    assert not (batch.parent / "applied").exists()
    # ONE clear warning carrying the replacement text.
    skipped = [r for r in caplog.records if "corrections: phase skipped" in r.getMessage()]
    assert len(skipped) == 1
    text = skipped[0].getMessage()
    assert "librarian.corrections.sensitive_fields" in text
    assert "routes:" in text and "page_type: person" in text


def test_correction_phase_summary_records_the_skip(
    tmp_path: Path, content_reader, open_test_store
) -> None:
    from athenaeum.corrections import run_correction_phase

    root = _root(tmp_path, _REMOVED_KEY_YAML)
    _queue_correction_batch(root)
    from athenaeum.storage import load_config

    store = open_test_store(root)
    summary = run_correction_phase(
        raw_store=store,
        wiki_store=store,
        knowledge_store=store,
        index=wiki_index(root / "wiki", reader=content_reader),
        config=load_config(root),
        escalate_one=lambda _r, _o: False,
    )
    assert summary["skipped_reason"] == "librarian.corrections.sensitive_fields"
    assert summary["batches_processed"] == 0
    assert summary["records_total"] == 0


def test_compile_with_unknown_top_level_key_exits_zero_and_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path, "libarian:\n  retire: true\nsearhc_backend: fts5\n")
    _write_tier0_raw(root, "p-0001", "Alice Example", "20260101T000000Z", "aaaa0001")

    # Opening the store reads the config too, unless the one `init` opened is still alive,
    # which depends on garbage collection. Open it first and count what the run warns.
    store = facade_for(root)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        rc = run(store)

    assert rc == 0
    assert list((root / "wiki").glob("p-0001-*.md"))
    unknown = [r for r in caplog.records if "unknown top-level config key" in r.getMessage()]
    assert len(unknown) == 1
    assert "libarian" in unknown[0].getMessage()
    assert "searhc_backend" in unknown[0].getMessage()


def test_parse_config_warns_once_on_unknown_key_and_never_raises(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        config = parse_config("serve:\n  port: 1\nbogus_section: {a: 1}\n", tmp_path)
    assert config["bogus_section"] == {"a": 1}  # carried through untouched
    msgs = [r.getMessage() for r in caplog.records if "unknown top-level" in r.getMessage()]
    assert len(msgs) == 1 and "bogus_section" in msgs[0]


def test_parse_config_silent_for_known_sections(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        parse_config("search_backend: fts5\nlibrarian:\n  retire: true\n", tmp_path)
    assert not [r for r in caplog.records if "unknown top-level" in r.getMessage()]
