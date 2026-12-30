# SPDX-License-Identifier: Apache-2.0
"""A store opened for writing writes its marker, a minimal ``athenaeum.yaml``, when it has
none (operator ruling on athenaeum#3646, 2026-12-14): on its first allowed write, so every
store written through is detected by the unbound-write refusal and a store opened only to
read writes nothing."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.init import write_default_config
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import local, wiki_dir
from athenaeum.storage.loading import load_config


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    return root


def _write_once(store: object, root: Path) -> None:
    with acting_as(Caller.system("cli")):
        storage.dir_view(root / "wiki").pages.put("a.md", b"x")


def test_a_store_marks_its_root_on_its_first_write(tmp_path: Path) -> None:
    root = _root(tmp_path)
    before = load_config(root)
    store = storage.open_facade({"storage": {"history": "none"}}, root, cache_dir=tmp_path / "c")
    assert not (root / "athenaeum.yaml").exists()  # opened, nothing written yet
    _write_once(store, root)
    del store
    assert local.is_config_marker(root)
    assert load_config(root) == before  # the marker sets nothing
    assert wiki_dir._store_root_of(str(root / "wiki" / "a.md")) is not None


def test_a_store_opened_only_to_read_writes_nothing(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "wiki" / "a.md").write_text("x")
    store = storage.open_facade({"storage": {"history": "none"}}, root, cache_dir=tmp_path / "c")
    with acting_as(Caller.system("cli")):
        assert storage.dir_view(root / "wiki").pages.read("a.md") == b"x"
    del store
    assert not (root / "athenaeum.yaml").exists()


def test_an_existing_config_is_never_touched(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "athenaeum.yaml").write_text("storage: {history: none}\n")
    store = storage.open_facade(None, root, cache_dir=tmp_path / "c")
    _write_once(store, root)
    assert (root / "athenaeum.yaml").read_text() == "storage: {history: none}\n"
    assert not local.is_config_marker(root)


def test_ensure_config_marker_is_create_only(tmp_path: Path) -> None:
    assert local.ensure_config_marker(tmp_path) is True
    assert local.ensure_config_marker(tmp_path) is False
    (tmp_path / "athenaeum.yaml").write_text("x: 1\n")
    assert local.ensure_config_marker(tmp_path) is False
    assert (tmp_path / "athenaeum.yaml").read_text() == "x: 1\n"


def test_a_memory_store_gets_no_marker(tmp_path: Path) -> None:
    memory = _root(tmp_path / "m")
    store = storage.open_facade(
        {"storage": {"backend": "memory", "history": "none"}}, memory, cache_dir=tmp_path / "c2"
    )
    _write_once(store, memory)
    assert not (memory / "athenaeum.yaml").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_read_only_root_still_writes_and_says_why_it_is_unmarked(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path)
    mode = stat.S_IMODE(root.stat().st_mode)
    store = storage.open_facade({"storage": {"history": "none"}}, root, cache_dir=tmp_path / "c")
    root.chmod(0o555)
    try:
        with caplog.at_level(logging.WARNING), acting_as(Caller.system("cli")):
            storage.dir_view(root / "wiki").pages.put("a.md", b"x")  # wiki/ is writable
    finally:
        root.chmod(mode)
    del store
    assert (root / "wiki" / "a.md").read_bytes() == b"x"
    assert not (root / "athenaeum.yaml").exists()
    assert any("store marker" in r.getMessage() for r in caplog.records)


def test_init_replaces_the_marker_with_the_default_config(tmp_path: Path) -> None:
    root = _root(tmp_path)
    local.ensure_config_marker(root)
    write_default_config(root, history="none")
    text = (root / "athenaeum.yaml").read_text()
    assert not local.is_config_marker(root)
    assert "history: none" in text


@pytest.mark.parametrize("which", ["home", "an ancestor of home"])
def test_a_store_over_the_home_directory_is_refused_before_it_writes(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    which: str,
) -> None:
    """athenaeum#3646: the marker is never written at the home directory, the filesystem
    root or any ancestor of home; a store rooted there refuses its write, naming it."""
    home = tmp_path / "home"
    (home / "wiki").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    root = home if which == "home" else tmp_path
    store = storage.open_facade({"storage": {"history": "none"}}, root, cache_dir=tmp_path / "c")
    with pytest.raises(local.LocalRefusal, match="refusing to make .* a store's root"):
        with acting_as(Caller.system("cli")):
            store.put(store.ref_for_path(root / "wiki" / "a.md"), b"x")
    assert not (root / "athenaeum.yaml").exists()
    assert not (root / "wiki" / "a.md").exists()
    # A store of its own, outside that root (which owns, and would gate, everything under
    # it), marks its root as usual.
    beside = tmp_path_factory.mktemp("beside") / "kb"
    (beside / "wiki").mkdir(parents=True)
    other = storage.open_facade({"storage": {"history": "none"}}, beside, cache_dir=tmp_path / "c2")
    _write_once(other, beside)
    assert local.is_config_marker(beside)


def test_the_home_refusal_holds_for_every_write_not_only_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / "wiki").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    store = storage.open_facade({"storage": {"history": "none"}}, home, cache_dir=tmp_path / "c")
    for name in ("a.md", "b.md"):
        with pytest.raises(local.LocalRefusal, match="refusing to make"):
            with acting_as(Caller.system("cli")):
                store.put(store.ref_for_path(home / "wiki" / name), b"x")
    assert not (home / "wiki" / "a.md").exists() and not (home / "wiki" / "b.md").exists()


def test_a_configured_store_at_home_writes_normally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#3646: the refusal is only for creating a marker; a store whose
    athenaeum.yaml already exists at $HOME (configured by its owner) is not refused."""
    home = tmp_path / "home"
    (home / "wiki").mkdir(parents=True)
    (home / "athenaeum.yaml").write_text("storage: {history: none}\n")
    monkeypatch.setenv("HOME", str(home))
    store = storage.open_facade(None, home, cache_dir=tmp_path / "c")
    with acting_as(Caller.system("cli")):
        store.put(store.ref_for_path(home / "wiki" / "a.md"), b"x")
    assert (home / "wiki" / "a.md").read_bytes() == b"x"
    assert (home / "athenaeum.yaml").read_text() == "storage: {history: none}\n"


@pytest.mark.parametrize("shape", ["directory", "dangling symlink"])
def test_a_non_file_athenaeum_yaml_at_home_does_not_skip_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    home = tmp_path / "home"
    (home / "wiki").mkdir(parents=True)
    if shape == "directory":
        (home / "athenaeum.yaml").mkdir()
    else:
        (home / "athenaeum.yaml").symlink_to(tmp_path / "missing.yaml")
    monkeypatch.setenv("HOME", str(home))
    store = storage.open_facade({"storage": {"history": "none"}}, home, cache_dir=tmp_path / "c")
    with pytest.raises(storage.StorageConfigError, match="cannot be used"):
        with acting_as(Caller.system("cli")):
            store.put(store.ref_for_path(home / "wiki" / "a.md"), b"x")
    assert not (home / "wiki" / "a.md").exists()
