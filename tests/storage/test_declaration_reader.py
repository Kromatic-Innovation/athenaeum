# SPDX-License-Identifier: Apache-2.0
"""The ungated declaration reader (athenaeum#3269).

The authorizer reads a store's ``_store/access.yaml`` while it decides a call, so
the read must not re-enter the directory view's gate or write an access-audit row.
``storage.local.read_store_declaration`` opens the file directly; only
``store_access.load_store_declaration`` (which the authorizer's rights table and
routing call) may use it. The loader-level behaviour is tested with the sync lane's
own tests.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import athenaeum
from athenaeum.storage import local

SRC = Path(athenaeum.__file__).parent
ALLOWED = {SRC / "store_access.py", SRC / "storage" / "local.py"}
RELPATH = "_store/access.yaml"


def test_only_the_declaration_loader_uses_the_reader() -> None:
    users = {
        path
        for path in SRC.rglob("*.py")
        if "read_store_declaration" in path.read_text(encoding="utf-8")
    }
    assert users <= ALLOWED, sorted(str(p) for p in users - ALLOWED)


def test_absent_declaration_is_none(tmp_path: Path) -> None:
    assert local.read_store_declaration(tmp_path, RELPATH) is None


def test_present_declaration_text_is_returned(tmp_path: Path) -> None:
    (tmp_path / "_store").mkdir()
    (tmp_path / "_store" / "access.yaml").write_text("version: 1\n", encoding="utf-8")
    assert local.read_store_declaration(tmp_path, RELPATH) == "version: 1\n"


def test_undecodable_declaration_raises(tmp_path: Path) -> None:
    (tmp_path / "_store").mkdir()
    (tmp_path / "_store" / "access.yaml").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(UnicodeDecodeError):
        local.read_store_declaration(tmp_path, RELPATH)


def test_dangling_symlink_counts_as_present_and_raises(tmp_path: Path) -> None:
    (tmp_path / "_store").mkdir()
    try:
        (tmp_path / "_store" / "access.yaml").symlink_to(tmp_path / "missing")
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(OSError):
        local.read_store_declaration(tmp_path, RELPATH)
