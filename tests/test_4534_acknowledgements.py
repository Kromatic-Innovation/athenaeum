# SPDX-License-Identifier: Apache-2.0
"""A broken byte in the observe-report acknowledgements stops no note (athenaeum#4534)."""

from __future__ import annotations

from pathlib import Path

import anthropic as anthropic_mod
import pytest

from athenaeum import embedding
from athenaeum.librarian import run
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _scripted_responder,
    _seed_root,
    _store_over,
)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_broken_byte_in_the_acknowledgements_stops_no_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(embedding, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(embedding, "_EF_LOADED", True)
    client = _FakeClient(_scripted_responder)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    root = _seed_root(tmp_path, "k", ["WidgetAlpha is a thing.\n"])
    (root / "wiki" / "_attribution_observe_report_acks.jsonl").write_bytes(b'{"ack_id": "\xff"}\n')

    assert run(_store_over(root), batch_mode=batch) == 0
    assert not list((root / "raw").rglob("*.md"))
