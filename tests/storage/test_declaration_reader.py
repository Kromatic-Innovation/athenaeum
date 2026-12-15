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


# -- a declaration is read only through real, byte-exact entries (athenaeum#3300) -------------


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")


def test_a_symlinked_declaration_is_refused_not_followed(tmp_path: Path) -> None:
    (tmp_path / "elsewhere.yaml").write_text("version: 1\n", encoding="utf-8")
    (tmp_path / "_store").mkdir()
    _link(tmp_path / "_store" / "access.yaml", tmp_path / "elsewhere.yaml")
    with pytest.raises(OSError):
        local.read_store_declaration(tmp_path, RELPATH)


def test_a_symlinked_store_directory_is_refused_not_followed(tmp_path: Path) -> None:
    (tmp_path / "evil").mkdir()
    (tmp_path / "evil" / "access.yaml").write_text("version: 1\n", encoding="utf-8")
    _link(tmp_path / "_store", tmp_path / "evil")
    with pytest.raises(OSError):
        local.read_store_declaration(tmp_path, RELPATH)


def test_a_sibling_that_folds_to_the_same_name_is_refused(tmp_path: Path) -> None:
    (tmp_path / "_store").mkdir()
    (tmp_path / "_store" / "access.yaml").write_text("version: 1\n", encoding="utf-8")
    try:
        (tmp_path / "_Store").mkdir()
    except FileExistsError:
        pytest.skip("this volume folds case: the sibling cannot exist")
    with pytest.raises(OSError):
        local.read_store_declaration(tmp_path, RELPATH)


def test_a_file_sibling_that_folds_to_the_declaration_is_refused(tmp_path: Path) -> None:
    (tmp_path / "_store").mkdir()
    (tmp_path / "_store" / "access.yaml").write_text("version: 1\n", encoding="utf-8")
    (tmp_path / "_store" / "Access.yaml").write_text("version: 2\n", encoding="utf-8")
    if len(list((tmp_path / "_store").iterdir())) != 2:
        pytest.skip("this volume folds case: the sibling cannot exist")
    with pytest.raises(OSError):
        local.read_store_declaration(tmp_path, RELPATH)


def test_a_unicode_alias_of_the_declaration_is_refused(tmp_path: Path) -> None:
    from tests.env_contract import require

    require("case_folding_volume")
    # U+017F (long s) case-folds to ``s``; some volumes also fold it in a name lookup
    (tmp_path / "_ſtore").mkdir()
    (tmp_path / "_ſtore" / "acceſſ.yaml").write_text("version: 1\n", encoding="utf-8")
    if not (tmp_path / "_store" / "access.yaml").exists():
        pytest.skip("this volume does not fold U+017F in a name lookup")
    with pytest.raises(OSError):
        local.read_store_declaration(tmp_path, RELPATH)


def test_the_loader_reports_a_refused_declaration_as_invalid_never_absent(tmp_path: Path) -> None:
    from athenaeum.store_access import StoreDeclarationInvalid, load_store_declaration

    (tmp_path / "elsewhere.yaml").write_text("version: 1\n", encoding="utf-8")
    (tmp_path / "_store").mkdir()
    _link(tmp_path / "_store" / "access.yaml", tmp_path / "elsewhere.yaml")
    called: list[object] = []
    result = load_store_declaration(tmp_path, trust=lambda raw: called.append(raw) or raw)
    assert isinstance(result, StoreDeclarationInvalid)
    assert called == []  # the pin is never consulted, so never dropped


def test_a_surface_root_that_does_not_exist_has_no_declaration(tmp_path: Path) -> None:
    assert local.read_store_declaration(tmp_path / "missing", RELPATH) is None
