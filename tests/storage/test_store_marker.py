# SPDX-License-Identifier: Apache-2.0
"""Opening a store writes its marker, a minimal ``athenaeum.yaml``, when it has none
(operator ruling on athenaeum#3646, 2026-12-14), so every store in use is detected by the
unbound-write refusal."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.config import write_default_config
from athenaeum.storage import local, wiki_dir
from athenaeum.storage.loading import load_config


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    return root


def test_opening_a_store_without_a_config_writes_the_marker(tmp_path: Path) -> None:
    root = _root(tmp_path)
    before = load_config(root)
    store = storage.open_facade({"storage": {"history": "none"}}, root, cache_dir=tmp_path / "c")
    del store
    assert local.is_config_marker(root)
    assert load_config(root) == before  # the marker sets nothing
    assert wiki_dir._store_root_of(str(root / "wiki" / "a.md")) is not None


def test_an_existing_config_is_never_touched(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "athenaeum.yaml").write_text("storage: {history: none}\n")
    storage.open_facade(None, root, cache_dir=tmp_path / "c")
    assert (root / "athenaeum.yaml").read_text() == "storage: {history: none}\n"
    assert not local.is_config_marker(root)


def test_ensure_config_marker_is_create_only(tmp_path: Path) -> None:
    assert local.ensure_config_marker(tmp_path) is True
    assert local.ensure_config_marker(tmp_path) is False
    (tmp_path / "athenaeum.yaml").write_text("x: 1\n")
    assert local.ensure_config_marker(tmp_path) is False
    assert (tmp_path / "athenaeum.yaml").read_text() == "x: 1\n"


def test_a_missing_root_or_a_memory_store_gets_no_marker(tmp_path: Path) -> None:
    absent = tmp_path / "absent"
    storage.open_facade({"storage": {"history": "none"}}, absent, cache_dir=tmp_path / "c")
    assert not (absent / "athenaeum.yaml").exists()
    memory = _root(tmp_path / "m")
    storage.open_facade({"storage": {"backend": "memory"}}, memory, cache_dir=tmp_path / "c2")
    assert not (memory / "athenaeum.yaml").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_read_only_root_still_opens_and_says_why_it_is_unmarked(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path)
    mode = stat.S_IMODE(root.stat().st_mode)
    root.chmod(0o555)
    try:
        with caplog.at_level(logging.WARNING):
            storage.open_facade({"storage": {"history": "none"}}, root, cache_dir=tmp_path / "c")
    finally:
        root.chmod(mode)
    assert not (root / "athenaeum.yaml").exists()
    assert any("store marker" in r.getMessage() for r in caplog.records)


def test_init_replaces_the_marker_with_the_default_config(tmp_path: Path) -> None:
    root = _root(tmp_path)
    local.ensure_config_marker(root)
    write_default_config(root, history="none")
    text = (root / "athenaeum.yaml").read_text()
    assert not local.is_config_marker(root)
    assert "history: none" in text
