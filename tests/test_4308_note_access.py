# SPDX-License-Identifier: Apache-2.0
"""A page made from a note has the note's access on either transport (athenaeum#4308)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch_state
from athenaeum.batch import process_batch_run
from athenaeum.intake import discover_raw_files
from athenaeum.models import TokenUsage, parse_frontmatter
from tests.store_support import wiki_index
from tests.test_4308_late_things import _BOTH, compile_note
from tests.test_batch_mode import (
    FALLBACK_ACCESS,
    FALLBACK_TAGS,
    FALLBACK_TYPES,
    _collect,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _patch_uids,
    _scripted_responder,
    _seed_root,
    _store_over,
)

_FACT = "Standalone fact about WidgetAccess gadget.\n"


def _note(access: str) -> str:
    return f"---\naccess: {access}\n---\n\n{_FACT}"


def _access_of(root: Path, name: str = "widgetaccess") -> str:
    (page,) = (p for p in (root / "wiki").glob("*.md") if name in p.name)
    return str(parse_frontmatter(page.read_text())[0]["access"])


@_BOTH
@pytest.mark.parametrize(
    ("access", "kept"),
    [
        ("personal", "personal"),
        ("confidential", "confidential"),
        ("Confidential", "confidential"),
        ("internal", "internal"),
        ("open", "internal"),
    ],
)
def test_a_new_page_has_the_stricter_of_the_two_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, access: str, kept: str
) -> None:
    note = f"---\naccess: {access}\n---\n\nThe Marrowgate programme closed its books.\n"

    out = compile_note(tmp_path, monkeypatch, note, batch)

    assert _access_of(out.root, "marrowgate") == kept


@_BOTH
def test_a_note_without_a_level_leaves_the_page_as_classified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = "The Marrowgate programme closed its books.\n"

    out = compile_note(tmp_path, monkeypatch, note, batch)

    assert _access_of(out.root, "marrowgate") == "internal"


def _spill(
    tmp_path: Path, knob: str, content_reader: Any
) -> tuple[Path, Path, _FakeClient, _FakeClient]:
    """Submit a note's *knob* batch and leave it running, as a stopped run does."""
    root = _seed_root(tmp_path, "kb", [_note("confidential")])
    cache = tmp_path / "kb-cache"
    cache.mkdir()
    classify = _FakeClient(_scripted_responder, allow_sync=False, never_end=knob == "classify")
    write = _FakeClient(_scripted_responder, allow_sync=False, never_end=knob == "write")
    process_batch_run(
        discover_raw_files(_store_over(root), reader=content_reader),
        wiki_index(root / "wiki", reader=content_reader),
        _store_over(root),
        classify,
        FALLBACK_TYPES,
        FALLBACK_TAGS,
        FALLBACK_ACCESS,
        usage=TokenUsage(),
        config=None,
        max_api_calls=100,
        write_client=write,
        sleep=lambda _s: None,
        deadline=time.monotonic() - 1.0,
        cache_dir=cache,
    )
    (handle,) = batch_state.load(cache).values()
    assert handle.knob == knob
    classify.batches._never_end = write.batches._never_end = False
    return root, cache, classify, write


@pytest.mark.parametrize("knob", ["classify", "write"])
def test_a_batch_collected_by_a_later_run_keeps_the_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any, knob: str
) -> None:
    _patch_uids(monkeypatch)
    root, cache, classify, write = _spill(tmp_path, knob, content_reader)

    out = _collect(
        root, cache, classify, TokenUsage(), write_client=write, content_reader=content_reader
    )

    assert out.created == 1 and _access_of(root) == "confidential"


def test_a_write_batch_recorded_with_another_level_takes_the_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any
) -> None:
    _patch_uids(monkeypatch)
    root, cache, classify, write = _spill(tmp_path, "write", content_reader)
    path = batch_state.store_path(cache)
    recorded = path.read_text()
    assert '"access": "confidential"' in recorded
    path.write_text(recorded.replace('"access": "confidential"', '"access": "internal"'))

    _collect(root, cache, classify, TokenUsage(), write_client=write, content_reader=content_reader)

    assert _access_of(root) == "confidential"


@pytest.mark.parametrize("knob", ["classify", "write"])
def test_a_note_whose_level_changed_while_a_batch_ran_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any, knob: str
) -> None:
    _patch_uids(monkeypatch)
    root, cache, classify, write = _spill(tmp_path, knob, content_reader)
    (raw,) = (root / "raw" / "sessions").glob("*.md")
    raw.write_text(_note("personal"))

    out = _collect(
        root, cache, classify, TokenUsage(), write_client=write, content_reader=content_reader
    )

    # The answer is about the old text: it is not used, and the next run starts over.
    assert out.created == 0 and raw.exists()
    assert not list((root / "wiki").glob("*widgetaccess*"))
    process_batch_run(
        discover_raw_files(_store_over(root), reader=content_reader),
        wiki_index(root / "wiki", reader=content_reader),
        _store_over(root),
        classify,
        FALLBACK_TYPES,
        FALLBACK_TAGS,
        FALLBACK_ACCESS,
        usage=TokenUsage(),
        config=None,
        max_api_calls=100,
        write_client=write,
        sleep=lambda _s: None,
        cache_dir=cache,
    )
    assert _access_of(root) == "personal"
