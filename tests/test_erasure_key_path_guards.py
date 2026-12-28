# SPDX-License-Identifier: Apache-2.0
"""Erasure key-path guards (athenaeum#3554): config-time ``..`` refusal, a symlinked key
path refused on purge, and the contact index cache's local-file fallback kept unreachable
from configured callers."""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

import athenaeum
from athenaeum import erasure
from athenaeum.config_core import StorageConfigError
from athenaeum.storage_settings import resolve_erasure_key_source


def _cfg(path: str) -> dict[str, object]:
    return {"erasure": {"key_source": {"type": "local-file", "path": path}}}


def test_a_dotdot_key_path_through_a_symlink_is_refused_at_config_load(tmp_path: Path) -> None:
    real = tmp_path / "real" / "deeper"
    real.mkdir(parents=True)
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(StorageConfigError, match="'..' cannot be resolved"):
        resolve_erasure_key_source(_cfg(f"{tmp_path}/link/../key"))


def test_a_dotdot_key_path_under_a_missing_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(StorageConfigError, match="is refused"):
        resolve_erasure_key_source(_cfg(f"{tmp_path}/missing/../key"))


def test_a_plain_dotdot_key_path_is_collapsed(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    spec = resolve_erasure_key_source(_cfg(f"{tmp_path}/a/../b/key"))
    assert spec.path == tmp_path / "b" / "key"


def test_purge_refuses_a_symlinked_key_path_and_leaves_the_key(tmp_path: Path) -> None:
    real = tmp_path / "real-key"
    source = erasure.LocalFileKeySource(tmp_path / "other-key")
    source.load_or_create()
    (tmp_path / "other-key").rename(real)
    link = tmp_path / "linked-key"
    link.symlink_to(real)
    with pytest.raises(erasure.ErasureKeyError, match="symlink"):
        erasure.LocalFileKeySource(link).purge()
    assert link.is_symlink() and real.is_file()  # nothing was followed or removed


def test_purge_still_removes_a_regular_key_file(tmp_path: Path) -> None:
    path = tmp_path / "key"
    source = erasure.LocalFileKeySource(path)
    source.load_or_create()
    assert source.purge() is True
    assert not path.exists()


#: The cache calls whose ``key_source`` ``None`` means "the local file in cache_dir".
_KEYED = {"load_with_stats", "invalidate_with_key_source", "erase_contact_record"}
#: Frozen-signature wrappers that always use the local file.
_LOCAL_ONLY = {"load_contact_index", "invalidate_cached_record"}


def _calls_into_the_cache() -> list[tuple[str, ast.Call, str]]:
    src = Path(athenaeum.__file__).parent
    found = []
    for path in sorted(src.rglob("*.py")):
        if path.name == "contact_index_cache.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "contact_index_cache" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                if name in _KEYED | _LOCAL_ONLY:
                    found.append((os.fspath(path.relative_to(src)), node, name))
    return found


def test_the_local_file_fallback_is_unreachable_from_configured_callers() -> None:
    calls = _calls_into_the_cache()
    assert calls, "the guard found no caller: its scan is broken"
    bad = []
    for where, node, name in calls:
        if name in _LOCAL_ONLY:
            bad.append(f"{where}:{node.lineno} calls {name}, which always uses the local file")
            continue
        if name == "invalidate_with_key_source":
            given = node.args[3] if len(node.args) > 3 else None
        else:
            given = next((k.value for k in node.keywords if k.arg == "key_source"), None)
        if given is None or (isinstance(given, ast.Constant) and given.value is None):
            bad.append(f"{where}:{node.lineno} calls {name} without a configured key_source")
    assert not bad, "\n".join(bad)
