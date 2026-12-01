# SPDX-License-Identifier: Apache-2.0
"""The ungated declaration reader (athenaeum#3269).

The authorizer reads a store's ``_store/access.yaml`` while it decides a call, so
the read must not re-enter the directory view's gate or write an access-audit row.
Only the authorizer and routing may import the reader.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import athenaeum
from athenaeum import storage
from athenaeum.store_access import StoreDeclarationInvalid, load_store_declaration

SRC = Path(athenaeum.__file__).parent
ALLOWED = {SRC / "storage" / "authz.py", SRC / "storage" / "routing.py"}
READER = "athenaeum.storage.declaration"


def _imports_reader(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == READER or (
                module == "athenaeum.storage" and any(a.name == "declaration" for a in node.names)
            ):
                return True
            if node.level and module.split(".")[0] == "declaration":
                return True
        elif isinstance(node, ast.Import) and any(a.name == READER for a in node.names):
            return True
    return False


def test_only_the_authorizer_and_routing_import_the_reader() -> None:
    importers = {
        path
        for path in SRC.rglob("*.py")
        if path.name != "declaration.py"
        and _imports_reader(ast.parse(path.read_text(encoding="utf-8")))
    }
    assert importers <= ALLOWED, sorted(str(p) for p in importers - ALLOWED)
    assert SRC / "storage" / "routing.py" in importers


def test_the_public_door_is_exported_from_the_package() -> None:
    assert "read_store_declaration" in storage.__all__
    assert storage.read_store_declaration is not None


def test_absent_declaration_is_none(tmp_path: Path) -> None:
    assert storage.read_store_declaration(tmp_path) is None
    assert load_store_declaration(tmp_path) is None


def test_present_declaration_text_is_returned(tmp_path: Path) -> None:
    (tmp_path / "_store").mkdir()
    (tmp_path / "_store" / "access.yaml").write_text("version: 1\n", encoding="utf-8")
    assert storage.read_store_declaration(tmp_path) == "version: 1\n"


def test_undecodable_declaration_is_invalid_not_an_exception(tmp_path: Path) -> None:
    (tmp_path / "_store").mkdir()
    (tmp_path / "_store" / "access.yaml").write_bytes(b"\xff\xfe\x00bad")
    assert isinstance(load_store_declaration(tmp_path), StoreDeclarationInvalid)


def test_dangling_symlink_is_invalid_not_absent(tmp_path: Path) -> None:
    (tmp_path / "_store").mkdir()
    try:
        (tmp_path / "_store" / "access.yaml").symlink_to(tmp_path / "missing")
    except OSError:
        pytest.skip("symlinks unavailable")
    assert isinstance(load_store_declaration(tmp_path), StoreDeclarationInvalid)
